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


# ---------------------------------------------------------------------------------------------------------------------
# Red alert placement (colony S3, docs/COLONY_S3_DEFENSE_2026-12-08.md). A player calls a red alert at their base; Lua
# (ZNS_Defense) places its defenders at once with a plain rule (best-facing spots first, nearest man) and sends one
# `defense` line: { npc = "~def:<base>", aid, d = { cx, cy, kind, n, sx, sy (the threat's side, if a warning gave it),
# spots = [ { i, x, y, z, inside, k = post | route } ], men = [ { id, w = gun | melee | none, hp, hurt, x, y } ] } }.
# We answer with call "defense": { aid, v = 1, a = { npc id: spot i | 0 hold | -1 shelter }, why }. Lua checks every
# entry and keeps its own placement for anything missing. Clarity, not power: we only choose who stands where.
#   guns      the spots facing the threat, indoors or upstairs (cover and sight lines), a raid more than a horde
#   melee     ground-floor spots facing it (the doors they come through); against a horde, inside rather than out
#   hurt      (still armed) the back and the inside: they hold, they don't lead
#   the back  with 3+ defenders and a known side, one keeps the far side (the one who adds least at the front)
#   spread    every spot first; extra people double up on the best-facing spots
DEF_W_FACE = 2.0          # facing the threat (-1..1) weighs this much
DEF_W_COVER_GUN = 0.6     # a gun indoors
DEF_W_UP_GUN = 0.8        # a gun upstairs
DEF_W_DOOR_MELEE = 0.5    # melee on the ground floor outdoors facing them (a doorway, the yard)
DEF_W_HORDE_INSIDE = 0.7  # melee against a horde: inside walls rather than out
DEF_W_DIST = 1 / 40.0     # each tile to walk costs this much
DEF_HURT_HP = 70          # at or under: weak, kept back
DEF_BACK_FROM = 3
DEF_MAX_MEN = 12


class DefensePlanner:
    """Places a base's defenders by threat side (pure: no memory, so it runs even without the memory store)."""

    name = "defense"

    @staticmethod
    def _num(v, d=0.0):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d

    def side(self, d):
        sx, sy = self._num(d.get("sx")), self._num(d.get("sy"))
        ln = math.hypot(sx, sy)
        if ln < 1e-6:
            return None
        return sx / ln, sy / ln

    def facing(self, s, cx, cy, side):
        if side is None:
            return 0.0
        dx, dy = s["x"] - cx, s["y"] - cy
        ln = math.hypot(dx, dy)
        if ln < 0.5:
            return 0.0
        return (dx * side[0] + dy * side[1]) / ln

    def score(self, m, s, face, kind):
        w, hp = m["w"], m["hp"]
        weak = m["hurt"] or hp <= DEF_HURT_HP
        v = DEF_W_FACE * (-face if weak else face)
        up = s["z"] > 0
        if w == "gun":
            if s["inside"]:
                v += DEF_W_COVER_GUN
            if up:
                v += DEF_W_UP_GUN
            if kind in ("raid", "hostile"):
                v += 0.3 * face
        else:
            if up:
                v -= DEF_W_UP_GUN
            if kind == "horde":
                v += DEF_W_HORDE_INSIDE if s["inside"] else -DEF_W_HORDE_INSIDE
            elif not s["inside"] and face > 0.3:
                v += DEF_W_DOOR_MELEE
        if weak and s["inside"]:
            v += 0.5
        v -= DEF_W_DIST * math.hypot(m["x"] - s["x"], m["y"] - s["y"])
        return v

    def clean(self, d):
        spots, men = [], []
        for s in d.get("spots") if isinstance(d.get("spots"), list) else []:
            if isinstance(s, dict) and isinstance(s.get("i"), int) and not isinstance(s.get("i"), bool):
                spots.append({"i": s["i"], "x": self._num(s.get("x")), "y": self._num(s.get("y")),
                              "z": self._num(s.get("z")), "inside": bool(s.get("inside")), "k": s.get("k")})
        for m in d.get("men") if isinstance(d.get("men"), list) else []:
            if isinstance(m, dict) and isinstance(m.get("id"), str) and 0 < len(m["id"]) <= 32:
                men.append({"id": m["id"], "w": m.get("w") if m.get("w") in ("gun", "melee", "none") else "none",
                            "hp": self._num(m.get("hp"), 100.0), "hurt": bool(m.get("hurt")),
                            "x": self._num(m.get("x")), "y": self._num(m.get("y"))})
        return spots, men[:DEF_MAX_MEN]

    def place(self, d):
        """-> ({ npc id: spot i | 0 | -1 }, why)."""
        spots, men = self.clean(d)
        if not men:
            return {}, "nobody"
        if not spots:
            return {m["id"]: (0 if m["w"] != "none" else -1) for m in men}, "hold"
        cx, cy = self._num(d.get("cx")), self._num(d.get("cy"))
        side = self.side(d)
        kind = d.get("kind") if isinstance(d.get("kind"), str) else "unknown"
        face = {s["i"]: self.facing(s, cx, cy, side) for s in spots}
        out = {}
        fighters = [m for m in men if m["w"] != "none"]
        for m in men:
            if m["w"] == "none":
                out[m["id"]] = -1               # Lua sends fighters only; an unarmed one goes to the shelter
        # the back first: the far spot goes to whoever loses least by standing there
        taken = set()
        if side is not None and len(fighters) >= DEF_BACK_FROM and len(spots) >= 2:
            back = min(spots, key=lambda s: (face[s["i"]], s["i"]))
            front_best = {m["id"]: max(self.score(m, s, face[s["i"]], kind) for s in spots if s is not back)
                          for m in fighters}
            keeper = min(fighters, key=lambda m: (front_best[m["id"]] - self.score(m, back, face[back["i"]], kind),
                                                  m["id"]))
            out[keeper["id"]] = back["i"]
            taken.add(back["i"])
        # then every free spot once, the best (man, spot) pairs first
        pairs = sorted(((self.score(m, s, face[s["i"]], kind), m["id"], s["i"]) for m in fighters
                        for s in spots if m["id"] not in out and s["i"] not in taken), key=lambda p: (-p[0], p[1], p[2]))
        for v, mid, si in pairs:
            if mid in out or si in taken:
                continue
            out[mid] = si
            taken.add(si)
        # more people than spots: they double up where they help most
        for m in fighters:
            if m["id"] not in out:
                best = max(spots, key=lambda s: (self.score(m, s, face[s["i"]], kind), -s["i"]))
                out[m["id"]] = best["i"]
        return out, ("side" if side is not None else "spread")

    def on_defense(self, npc, msg):
        """The `call` args for a `defense` line, or None."""
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            return None
        a, why = self.place(d)
        if not a:
            return None
        log.debug("%s defense alert %s: %s (%s)", npc, aid, a, why)
        return {"aid": aid, "v": 1, "a": a, "why": why}
# ---------------------------------------------------------------------------------------------------------------------
# Squad tactics (lane C, 12-12, docs/LANE_C_2026-12-12.md). NPCs who know each other and fight zombies close together
# (Lua's group pass, ZNS_FightTactics.groups) send one `squad` line every 2 s while it lasts:
#   { npc = "~sq:<lowest id>", aid, d = { men = [ { id, x, y, w = gun | melee | none, hp, sk (weapon skill 0..10),
#     st (style), on (standing zombies within 2 tiles), tk (zombies it takes on) } ], zs = [ { x, y } ] (the nearest
#     12 standing zombies), need (zombies that drag one down: 2 / 3 / 6), cor (someone is cornered) } }
# We answer with call "squad": { aid, v = 1, mode = hold | fall, why, cover = { coverer id: covered id }, rx, ry }.
# Lua checks every entry (both in the group, both fighting) and keeps its own rules for the rest; a cornered member
# holds whatever we say (the fight's floor), and nobody's courage, damage or zombies change: we only pick who helps
# whom and whether the group goes together.
#   fall back   when the zombies near the group outnumber what its members take on together by more than one (Lua's
#               own rule), or SQ_FALL_HURT of them are hurt and the zombies are no fewer than they take: players back
#               out at a median of full health (Pulse priors 12-09: hp_at_retreat median 100, hurt in 2-3 % of fights),
#               so a group that is getting hurt leaves; the rally point is SQ_RALLY tiles from its middle, away from
#               the zombies' middle
#   cover       each member most in trouble (zombies on it at or over the drag-down count minus one, hurt, or green)
#               gets the strongest free member who is not in trouble itself; a gun covers from where it stands, so a
#               shooter is the first pick for someone on the far side. Nobody covers two.
SQ_MAX_MEN = 8
SQ_MAX_ZS = 12
SQ_RALLY = 10            # tiles from the group's middle, away from the zombies
SQ_FALL_HURT = 0.5       # this share of the members hurt (under SQ_HURT_HP) ...
SQ_HURT_HP = 85          # ... = they back out together (players back out at full health: hurt is the signal)
SQ_NEAR = 6              # zombies this close to the group's middle count
SQ_GREEN = 2             # a weapon skill at or under this: a green fighter, covered first


class SquadPlanner:
    """Who covers whom in an NPC group fight, and whether it holds or falls back (pure: no memory)."""

    name = "squad"

    @staticmethod
    def _num(v, d=0.0):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d

    def clean(self, d):
        men, zs = [], []
        for m in d.get("men") if isinstance(d.get("men"), list) else []:
            if isinstance(m, dict) and isinstance(m.get("id"), str) and 0 < len(m["id"]) <= 32:
                men.append({"id": m["id"], "x": self._num(m.get("x")), "y": self._num(m.get("y")),
                            "w": m.get("w") if m.get("w") in ("gun", "melee", "none") else "none",
                            "hp": self._num(m.get("hp"), 100.0), "sk": max(0.0, min(10.0, self._num(m.get("sk")))),
                            "st": m.get("st") if isinstance(m.get("st"), str) else "steady",
                            "on": max(0, int(self._num(m.get("on")))), "tk": max(1, int(self._num(m.get("tk"), 1)))})
        for z in d.get("zs") if isinstance(d.get("zs"), list) else []:
            if isinstance(z, dict):
                zs.append((self._num(z.get("x")), self._num(z.get("y"))))
        return men[:SQ_MAX_MEN], zs[:SQ_MAX_ZS]

    def strength(self, m):
        """How much a member holds up: its weapon, skill and health (0..~3)."""
        base = {"none": 0.3, "melee": 1.0, "gun": 1.2}[m["w"]]
        return base * (0.6 + 0.08 * m["sk"]) * max(0.2, m["hp"] / 100.0)

    def trouble(self, m, need):
        """How much a member needs help (0 = none)."""
        v = 0.0
        if m["on"] >= max(1, need - 1):
            v += 1.0 + (m["on"] - (need - 1)) * 0.5
        if m["hp"] < SQ_HURT_HP:
            v += (SQ_HURT_HP - m["hp"]) / 40.0
        if m["sk"] <= SQ_GREEN and m["on"] > 0:
            v += 0.5
        if m["w"] == "none" and m["on"] > 0:
            v += 0.7
        return v

    def plan(self, d):
        """-> (mode, why, cover { id: id }, rally (x, y) or None)."""
        men, zs = self.clean(d)
        if len(men) < 2:
            return "hold", "alone", {}, None
        need = int(self._num(d.get("need"), 3)) or 3
        cx = sum(m["x"] for m in men) / len(men)
        cy = sum(m["y"] for m in men) / len(men)
        near = [z for z in zs if math.hypot(z[0] - cx, z[1] - cy) <= SQ_NEAR]
        takes = sum(m["tk"] for m in men)
        hurt = sum(1 for m in men if m["hp"] < SQ_HURT_HP)
        rally = None
        mode, why = "hold", "holds"
        if not d.get("cor"):
            if len(near) > takes + 1:
                mode, why = "fall", "%d near, they take %d" % (len(near), takes)
            elif hurt >= SQ_FALL_HURT * len(men) and len(near) >= takes:
                mode, why = "fall", "%d of %d hurt with %d near" % (hurt, len(men), len(near))
        if mode == "fall" and zs:
            zx = sum(z[0] for z in zs) / len(zs)
            zy = sum(z[1] for z in zs) / len(zs)
            dx, dy = cx - zx, cy - zy
            ln = math.hypot(dx, dy)
            if ln > 0.1:
                rally = (round(cx + dx / ln * SQ_RALLY), round(cy + dy / ln * SQ_RALLY))
        cover = {}
        if mode == "hold":
            needy = sorted((m for m in men if self.trouble(m, need) > 0), key=lambda m: (-self.trouble(m, need), m["id"]))
            busy = set()
            for m in needy:
                busy.add(m["id"])
            for m in needy:
                free = [o for o in men if o["id"] not in busy and o["w"] != "none" and self.trouble(o, need) == 0]
                if not free:
                    break
                # the strongest; a gun first for someone more than 3 tiles off (it covers from where it stands)
                def pick(o, m=m):
                    far = math.hypot(o["x"] - m["x"], o["y"] - m["y"])
                    return (-(self.strength(o) + (0.5 if o["w"] == "gun" and far > 3 else 0) - far * 0.05), o["id"])
                best = min(free, key=pick)
                cover[best["id"]] = m["id"]
                busy.add(best["id"])
            if cover:
                why = "holds, %d covered" % len(cover)
        return mode, why, cover, rally

    def on_squad(self, npc, msg):
        """The `call` args for a `squad` line, or None."""
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            return None
        mode, why, cover, rally = self.plan(d)
        out = {"aid": aid, "v": 1, "mode": mode, "why": why[:60]}
        if cover:
            out["cover"] = dict(list(cover.items())[:SQ_MAX_MEN])
        if rally is not None:
            out["rx"], out["ry"] = rally
        log.debug("%s squad %s: %s (%s) cover %s", npc, aid, mode, why, cover)
        return out
