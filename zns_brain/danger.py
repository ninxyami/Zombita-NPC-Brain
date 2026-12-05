"""Danger plans (docs/DANGER_PLANS_DESIGN_2026-11-11.md): while an NPC is in danger Lua sends `danger` lines (at most
one every 2 s per NPC) and the engine answers at once with a short-lived plan (call fn "danger", ttl a few seconds)
that Lua's reflexes follow: fight, retreat (and where to) or hold the house, whom to guard or go back for, how brave
for now, gun or knife. Lua's own reflex rules always win for an immediate threat; no answer = today's Lua behaviour.

The reasons are the engine's own memory: its wounds, friends near and how it feels about them, what a player near
did to it (trauma, opinions), this area's history (heat map, place lessons from the long-term memory), and the
refuges and doors that worked before (`dangerEnd` lines teach it).

The choice itself is a policy over one feature row, so a fight-style model trained on Zombita Pulse data can later
replace or bias RulesPolicy (`src = "pulse"`) without any change on the Lua side.
"""

import logging
import math

from .mind import CELL, HEAT_HURT, HEAT_HOT, need

log = logging.getLogger("zns_brain.danger")

TAKE = {"none": 1, "melee": 2, "gun": 3}     # = ZNS_FightData.MAX_TAKE (fist, armed, veteran with a gun's range)
REFUGE_R = 60          # a refuge further than this isn't a retreat, it's a trip
REFUGE_CLEAR = 6       # a refuge with a zombie this close to it is no refuge
TTL = {"fight": 4, "retreat": 6, "hold": 6}
LOW_HP = 40
SAVE_AMMO_AT = 6       # rounds left (magazine + spare): at or under, only for a crowd or a friend down
FRIEND_TRUST = 0.3     # the engine's opinion (-1..1) that makes someone worth going back for
FEARED = -0.4          # and the one that makes it keep away from them


class RulesPolicy:
    """The plan from the feature row (DangerBrain.features). A Pulse fight-style model has the same `decide`."""

    name = "rules"

    def decide(self, f):
        take = TAKE.get(f["armed"], 1) + (1 if f["bravery"] >= 75 else 0)
        plan = {"src": self.name}
        brave = 0
        if f["shaken"]:
            brave -= 10
        if f["help"] is not None and f["hp"] >= LOW_HP and f["z"] <= take + 1:
            plan.update(mode="fight", help=f["help"], target="guard", guard=f["help"],
                        why="help_friend", wv={"who": f["help_name"]})
            brave += 20
        elif f["inside"] and not f["fighting"] and f["z"] <= 4 and f["hp"] >= LOW_HP and f["feared"] is None:
            # already behind walls: shut the doors and stay put rather than run out into them
            plan.update(mode="hold", why="danger_hold")
        elif f["hp"] < LOW_HP or f["z"] > take or f["feared"] is not None or (f["bad_place"] and not f["fighting"]):
            plan.update(mode="retreat")
            brave -= 25
            if f["hp"] < LOW_HP:
                plan["why"] = "danger_hurt"
            elif f["feared"] is not None:
                plan.update(why="wary_of", wv={"who": f["feared_name"]})
            elif f["bad_place"]:
                plan["why"] = "danger_place"
            else:
                plan["why"] = "danger_crowd"
        elif f["armed"] != "none" and f["hp"] >= 60 and f["z"] <= take:
            plan.update(mode="fight", why="danger_fight")
            brave += 10
        else:
            plan.update(mode="retreat", why="danger_crowd")
            brave -= 10
        if plan["mode"] == "retreat" and f["refuge"] is not None:
            plan["to"] = f["refuge"]
            if f["refuge"]["kind"] == "refuge":
                plan["why"] = "danger_refuge"
        if f["armed"] == "gun":
            crowd = f["z"] >= 3 or f["friend_down"]
            low = f["ammo"] is not None and f["ammo"] <= SAVE_AMMO_AT
            plan["ammo"] = "free" if crowd or not (low or f["z"] <= 1) else "save"
            plan["weapon"] = "gun" if plan["ammo"] == "free" else "melee"
        plan["brave"] = max(-30, min(30, brave))
        plan["ttl"] = TTL[plan["mode"]]
        return plan


class DangerBrain:
    def __init__(self, mind, policy=None):
        self.mind = mind
        self.db = mind.db
        self.policy = policy or RulesPolicy()
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS danger_refuges (npc TEXT NOT NULL, cx INTEGER NOT NULL, cy INTEGER NOT NULL,
            x INTEGER, y INTEGER, z INTEGER, ok INTEGER DEFAULT 0, bad INTEGER DEFAULT 0, gt REAL,
            PRIMARY KEY (npc, cx, cy));
        """)
        self.db.commit()
        self.last = {}            # npc -> the plan it was last sent (what dangerEnd judges)

    # ------------------------------------------------------------------ the feature row
    def features(self, npc, d, rec, gt):
        rec = rec or {}
        x, y = d.get("x"), d.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            x, y = rec.get("x") or 0, rec.get("y") or 0
        near = [z for z in (d.get("near") if isinstance(d.get("near"), list) else []) if isinstance(z, dict) and isinstance(z.get("x"), (int, float))]
        zs = d.get("z")
        f = {"x": x, "y": y, "z": int(zs) if isinstance(zs, (int, float)) and not isinstance(zs, bool) and
             math.isfinite(zs) and zs > 0 else len(near), "near": near,
             "hp": float(d.get("hp") if isinstance(d.get("hp"), (int, float)) else 100),
             "armed": d.get("armed") if d.get("armed") in TAKE else "none",
             "ammo": d.get("ammo") if isinstance(d.get("ammo"), (int, float)) else None,
             "inside": bool(d.get("inside")), "fighting": bool(d.get("fighting")), "hunted": bool(d.get("hunted")),
             "bravery": ((rec.get("traits") or {}).get("bravery") or 50),
             "home": d.get("home") if isinstance(d.get("home"), (int, float)) else None}
        trauma = [t for t in (rec.get("trauma") or []) if isinstance(t, dict)]
        f["shaken"] = sum(t.get("s") or 0 for t in trauma) >= 40 or need(rec, "safety") < 15
        # the people near: who it goes back for, who it keeps away from
        f["help"] = f["help_name"] = f["feared"] = f["feared_name"] = None
        f["friend_down"] = False
        best = None
        friends = d.get("friends")
        for p in friends if isinstance(friends, list) else []:
            who = p.get("who") if isinstance(p, dict) else None
            if not isinstance(who, str):
                continue
            trust, _, _ = self.mind.opinion(npc, who, gt, rec)
            # ZNS_Trauma.forBridge sends the person as "who" (its own record says "w"): before 11-27 only "w" was read,
            # so a trauma never made anyone feared here (sweep 11-20 engine #8)
            if any(t.get("who", t.get("w")) == who for t in trauma) or trust <= FEARED:
                f["feared"], f["feared_name"] = who, self.name_of(who, rec)
                continue
            hp = p.get("hp")
            # hp 0 is the worst trouble, not "fine" (`hp or 100` read it as 100 before 11-27)
            trouble = p.get("down") or (isinstance(hp, (int, float)) and not isinstance(hp, bool) and hp < 50)
            if trouble:
                f["friend_down"] = f["friend_down"] or bool(p.get("down"))
            if trust >= FRIEND_TRUST and trouble and (best is None or trust > best[0]):
                best = (trust, who)
        if best is not None:
            f["help"], f["help_name"] = best[1], self.name_of(best[1], rec)
        # this place: zombies gather here, or it learned to stay away (the long-term memory)
        f["heat"] = self.mind.heat_at(npc, x, y, gt)
        f["bad_place"] = f["heat"] >= HEAT_HOT * 2 or self.bad_place(npc, x, y, gt)
        f["refuge"] = self.refuge(npc, x, y, near, f["home"], rec, gt)
        return f

    @staticmethod
    def name_of(who, rec):
        return who if not str(who).startswith("ZNS_") else (((rec.get("rel") or {}).get(who) or {}).get("name") or who)

    def bad_place(self, npc, x, y, gt):
        night = False
        for key, px, py in self.db.execute("SELECT key, x, y FROM places WHERE npc=? AND abs(x-?)<12 AND abs(y-?)<12",
                                           (npc, x, y)):
            if self.mind.place_lesson(npc, key, night) == "bad" or self.mind.place_lesson(npc, key, True) == "bad":
                return True
        return False

    def refuge(self, npc, x, y, near, home_d, rec, gt):
        """Where to retreat: a place that worked before (a door it shut, a house it hid in), away from the zombies;
        else home when it's near and the zombies aren't on the way."""
        cx = sum(z["x"] for z in near) / len(near) if near else None
        cy = sum(z["y"] for z in near) / len(near) if near else None

        def ok_spot(px, py):
            if (px - x) ** 2 + (py - y) ** 2 > REFUGE_R * REFUGE_R:
                return False
            if any((z["x"] - px) ** 2 + (z["y"] - py) ** 2 < REFUGE_CLEAR * REFUGE_CLEAR for z in near):
                return False
            if cx is not None:
                # not through them: the refuge lies away from where they are
                ax, ay, bx, by = cx - x, cy - y, px - x, py - y
                la, lb = math.hypot(ax, ay), math.hypot(bx, by)
                if la > 0.5 and lb > 0.5 and (ax * bx + ay * by) / (la * lb) > 0.3:
                    return False
            return True

        best = None
        for rx, ry, rz, good, bad in self.db.execute("SELECT x, y, z, ok, bad FROM danger_refuges WHERE npc=? AND "
                                                     "ok > bad", (npc,)):
            if ok_spot(rx, ry):
                s = good - bad - math.hypot(rx - x, ry - y) / 30
                if best is None or s > best[0]:
                    best = (s, {"x": rx, "y": ry, "z": rz or 0, "kind": "refuge"})
        if best is not None:
            return best[1]
        h = rec.get("home")
        if h and isinstance(h.get("x"), (int, float)) and ok_spot(h["x"], h["y"]):
            return {"x": h["x"], "y": h["y"], "z": h.get("z") or 0, "kind": "home"}
        return None

    # ------------------------------------------------------------------ Lua's lines
    def on_danger(self, npc, d, rec, gt):
        """The plan for this danger line (the `call` args), or None."""
        if not isinstance(d, dict):
            return None
        f = self.features(npc, d, rec, gt)
        plan = self.policy.decide(f)
        if getattr(self, "priors", None) is not None:
            plan = self.priors.weigh_plan(npc, plan, f, rec, d)      # real players' fight odds (Pulse)
        self.last[npc] = plan
        log.debug("%s danger: %d zombies, hp %d -> %s", npc, f["z"], f["hp"], plan.get("mode"))
        return plan

    def on_end(self, npc, msg, gt):
        """How it went: a refuge that held is worth running to again; a place it got hurt is worth avoiding."""
        how, x, y = msg.get("how"), msg.get("x"), msg.get("y")
        plan = self.last.pop(npc, None)
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        if how in ("hurt", "bitten", "downed"):
            self.mind.add_heat(npc, x, y, HEAT_HURT, gt)
        to = (plan or {}).get("to")
        if how == "hid" or (to is not None and how in ("fled", "hid")):
            self.refuge_note(npc, x, y, msg.get("z") or 0, True, gt)
        elif to is not None and how in ("hurt", "bitten", "downed"):
            self.refuge_note(npc, to["x"], to["y"], to.get("z") or 0, False, gt)

    def refuge_note(self, npc, x, y, z, good, gt):
        cx, cy = int(x // CELL), int(y // CELL)
        self.db.execute("INSERT INTO danger_refuges (npc, cx, cy, x, y, z, ok, bad, gt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(npc, cx, cy) DO UPDATE SET ok = ok + excluded.ok, bad = bad + excluded.bad, "
                        "gt = excluded.gt", (npc, cx, cy, int(x), int(y), int(z), 1 if good else 0, 0 if good else 1, gt))
        self.db.commit()
