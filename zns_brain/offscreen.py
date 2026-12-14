"""Off-screen big steps (F3, ZNS_OffLife): the engine's answer for a far NPC with no body.

Lua asks a normal numbered question with ctx.far = true and ctx.off = { night, hod, danger (zombie pressure
0.05..3), food, water, homeless, hp, laidUp, loots, out, travelling, sick, noted, can = the intents that work
off-screen }, at most once a real minute per NPC, and carries the answer out one step per off-screen step (10 game
minutes near, 60 far): LOOT (a building at p.x/p.y), GO_HOME, GO_TO, CLAIM_HOME (move house), EAT DRINK COOK SLEEP
WASH HOBBY CHORE, REST IDLE HIDE (stay in).

The choice is the mind's own (mind.py: its places, heat map, promises, goals, needs) with the far facts put in, kept
to what works off-screen, and then what only matters out there:
- the houses it looted off-screen (offLoot events): one that still gave something is worth going back to, a picked
  over one (3 runs, or nothing found) isn't; with none known it tries the coolest direction on its heat map;
- an empty stock (off.food / off.water): a run is worth more the less it has left;
- zombie pressure (off.danger, 1 = an ordinary day): runs cost more above it, staying in gains;
- hurt (laidUp, low hp): it stays in and heals, no runs;
- dark: out in the dark it heads home, no runs at night unless it's starving;
- homeless: a free house (ctx.freeHouse) is worth moving into.
Every answer is a short plan: a run, then home, then eat.

The picked-over ledger (build 12, docs/ALIFE_152_GAP_2026-11-27.md; the engine audit 11-27 saw about 80% of
simulated runs go to buildings someone else had emptied): every offLoot line, whoever sent it, writes the house's
runs into one world table (off_picked, keyed by building). Lua's n is the house's own count, so the ledger knows
what everyone took. A house picked over (PICKED_RUNS runs, or a run that found nothing) is:
- never a far NPC's LOOT target again (its own houses, a new direction near it, or a place the mind chose);
- told to every NPC that knows the building (the mind's places.looted_gt), so near NPCs skip it too.
A house someone looted lately but not out is worth a little less. Lua also says which building it refused
(offLoot ask=x,y skip=key why=visited|home|base|safehouse|region|near): a private one is skipped by everyone for
SKIP_LONG_H, one with a player near only by the one that asked, for a couple of hours.

Loot knowledge (engine audit 11-27): the ledger above only heard of off-screen runs, so near NPCs kept walking to
buildings another NPC had just emptied (the sim: about 80% of runs). Lua now says "looted key=<x,y> keep=<h>" for
every building an NPC empties (ZNS_Senses.markLooted -> ZNS_Bridge.looted, keep = Se.LOOT_COOLDOWN_H). That goes into
one world table (world_looted, keyed by building) for keep game hours, Lua's own clock, so no "unlooted" line is
needed. Before each choice the asking NPC's own places take the mark (sync_looted: the mind's best_place skips them
until it ends; a near NPC also skips a house someone else ran off-screen in the last LATELY_H, whose real containers
lost their share), and a LOOT still aimed at such a building goes to the best place it knows that nobody emptied,
else loses up to LOOTED_COST (looted_filter: less the closer hunger or thirst is to critical, since Lua's LOOT still
brings supplies back). Far NPCs drop it like a picked-over house (ledger_filter); a far NPC may go back to a house
it ran itself while it still gives something (build 12).

The world (11-28, class World at the end): far traffic routed over the road graph (build 22, Roads,
docs/TRAFFIC_2026-11-27.md) and the sleep catch-up (beyond-idea 6, CatchUp, docs/SLEEP_CATCHUP_2026-11-27.md).
"""

import heapq
import json
import logging
import math
import os
import random

from . import intents
from .mind import Option, CRITICAL, HEAT_HURT, LOOT_AGAIN_H, need, night

log = logging.getLogger("zns_brain.offscreen")

PICKED_RUNS = 3            # = ZNS_OffLife: "a house near home is picked over" at its third run (OD.PICKED_RUNS)
LEDGER_KEEP_H = 24 * 60    # = ZNS_OffLifeData KEEP_H: Lua forgets a looted house after 60 days (it reads fresh again)
LEDGER_MAX = 5000          # houses in the world ledger at most (the oldest go first; SQLite, not ModData)
PRUNE_EVERY = 64           # ledger lines between prunes
NEAR_TILES = 8             # a point without a building key this close to a ledger house's corner is that house
LATELY_H = 24              # a house someone else looted this recently, not out yet: a little less worth it
LATELY_COST = 0.08         # per run there
SKIP_LONG_H = LOOT_AGAIN_H # a building Lua refused as private (a player's base, someone's home...): skipped this long
SKIP_NEAR_H = 2            # one it refused because a player was near: by that NPC, this long
PRIVATE = {"visited", "home", "base", "safehouse", "region"}
FRESH_TILES = 45           # a new direction: this far from home (Lua picks a real building around it)
STAY_IN = {"REST", "HIDE", "IDLE", "SLEEP"}
OUTSIDE = {"LOOT", "GO_TO", "CLAIM_HOME"}
LOOTED_KEEP_H = 24         # = ZNS_Senses Se.LOOT_COOLDOWN_H: a "looted" line without keep= counts this long
LOOTED_KEEP_MAX = 240      # a keep= past this (a bad line) is cut to it
LOOTED_COST = 0.35         # a near LOOT to a building someone emptied, with nowhere better known
BAD_TARGET = ("picked", "skip", "looted")
HURT_HEAT = {"scare": 0.5, "bruise": 0.8, "scratch": 1.0, "laceration": 1.5, "bite": HEAT_HURT}


class OffScreen:
    def __init__(self, mind):
        self.mind = mind
        self.db = mind.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS off_loot (npc TEXT NOT NULL, key TEXT NOT NULL, x REAL, y REAL, n INTEGER,
            found INTEGER, gt REAL, PRIMARY KEY (npc, key));
        CREATE TABLE IF NOT EXISTS off_picked (key TEXT PRIMARY KEY, x REAL, y REAL, n INTEGER, found INTEGER,
            gt REAL, npc TEXT);
        CREATE TABLE IF NOT EXISTS off_skip (key TEXT NOT NULL, npc TEXT NOT NULL, x REAL, y REAL, why TEXT,
            until_gt REAL, PRIMARY KEY (key, npc));
        CREATE TABLE IF NOT EXISTS world_looted (key TEXT PRIMARY KEY, x REAL, y REAL, gt REAL, until_gt REAL,
            npc TEXT);
        """)
        self.db.commit()
        self.lines = 0
        self.use_ledger = True          # False: each NPC knows only its own runs (as before build 12; for measuring)
        self.use_looted = True          # False: no world "looted" knowledge (as before 11-27; for measuring)
        self.stats = {"ledger": 0, "shared": 0, "skips": 0, "dropped": 0, "lately": 0, "looted": 0, "retarget": 0,
                      "looted_cost": 0}

    # ------------------------------------------------------------------ what Lua reports from off-screen
    def on_event(self, npc, kind, text, rec, gt):
        f = facts(text)
        if kind == "offLoot":
            key = f.get("key")
            got = sum(int(f.get(k) or 0) for k in ("f", "w", "m") if str(f.get(k) or "0").isdigit())
            self.note_skip(npc, f, gt)
            xy = key_xy(key)
            if xy is not None:
                x, y = xy
                n = int(f["n"]) if str(f.get("n") or "").isdigit() else 1
                self.db.execute("INSERT INTO off_loot (npc, key, x, y, n, found, gt) VALUES (?, ?, ?, ?, ?, ?, ?) "
                                "ON CONFLICT(npc, key) DO UPDATE SET n=excluded.n, found=excluded.found, gt=excluded.gt",
                                (npc, key, x, y, n, got, gt))
                self.note_run(npc, key, x, y, n, got, gt)
                self.db.commit()
        elif kind == "looted":
            self.note_looted(npc, f, gt)
        elif kind == "offHurt":
            w = HURT_HEAT.get(f.get("k"))
            pos = (rec or {}).get("x"), (rec or {}).get("y")
            if w is not None and isinstance(pos[0], (int, float)):
                self.mind.add_heat(npc, pos[0], pos[1], w, gt)

    # ------------------------------------------------------------------ the picked-over ledger (build 12)
    def note_run(self, npc, key, x, y, n, got, gt):
        """One run at a house, whoever made it: the world ledger, and a house picked over is told to everyone who
        knows it (the mind's places: near NPCs skip it too)."""
        self.db.execute("INSERT INTO off_picked (key, x, y, n, found, gt, npc) VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET n=excluded.n, found=excluded.found, gt=excluded.gt, "
                        "npc=excluded.npc WHERE excluded.gt >= off_picked.gt", (key, x, y, n, got, gt, npc))
        self.stats["ledger"] += 1
        if self.use_ledger and (n >= PICKED_RUNS or not got):
            cur = self.db.execute("UPDATE places SET looted_gt=? WHERE key=? AND (looted_gt IS NULL OR looted_gt < ?)",
                                  (gt, key, gt))
            self.stats["shared"] += max(0, cur.rowcount)
        self.lines += 1
        if self.lines % PRUNE_EVERY == 0:
            self.prune(gt)

    def note_skip(self, npc, f, gt):
        """offLoot ask=x,y skip=key why=...: the building the engine chose that Lua could not use."""
        why = f.get("why")
        xy = key_xy(f.get("skip"))
        if not self.use_ledger or xy is None or why not in PRIVATE and why != "near":
            return                       # no building there (Lua looted near home instead), or an older mod
        key = f["skip"]
        private = why in PRIVATE
        hours = SKIP_LONG_H if private else SKIP_NEAR_H
        self.db.execute("INSERT OR REPLACE INTO off_skip (key, npc, x, y, why, until_gt) VALUES (?, ?, ?, ?, ?, ?)",
                        (key, "*" if private else npc, xy[0], xy[1], why, gt + hours * 3600))
        # the mind's own places: as if emptied (gt - LOOT_AGAIN_H + hours ago), so it is skipped for `hours`
        mark = gt - (LOOT_AGAIN_H - hours) * 3600
        if private:
            self.db.execute("UPDATE places SET looted_gt=? WHERE key=? AND (looted_gt IS NULL OR looted_gt < ?)",
                            (mark, key, mark))
        else:
            self.db.execute("UPDATE places SET looted_gt=? WHERE npc=? AND key=? AND (looted_gt IS NULL OR "
                            "looted_gt < ?)", (mark, npc, key, mark))
        self.stats["skips"] += 1
        self.db.commit()

    # ------------------------------------------------------------------ loot knowledge (11-27)
    def note_looted(self, npc, f, gt):
        """"looted key=x,y keep=h": an NPC emptied that building. The world table, and every NPC that knows the
        building (the mind's places) skips it until gt + keep h."""
        key = f.get("key")
        xy = key_xy(key)
        if not self.use_looted or xy is None or len(key) > 64 or num(gt, None) is None:
            return
        keep = min(LOOTED_KEEP_MAX, max(1.0, num(_float(f.get("keep")), LOOTED_KEEP_H)))
        until = gt + keep * 3600
        self.db.execute("INSERT INTO world_looted (key, x, y, gt, until_gt, npc) VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET gt=excluded.gt, until_gt=excluded.until_gt, npc=excluded.npc "
                        "WHERE excluded.until_gt > world_looted.until_gt", (key, xy[0], xy[1], gt, until, npc))
        # the mind's places: as if emptied LOOT_AGAIN_H before `until`, so best_place skips it exactly that long
        mark = until - LOOT_AGAIN_H * 3600
        self.db.execute("UPDATE places SET looted_gt=? WHERE key=? AND (looted_gt IS NULL OR looted_gt < ?)",
                        (mark, key, mark))
        self.db.commit()
        self.stats["looted"] += 1
        self.lines += 1
        if self.lines % PRUNE_EVERY == 0:
            self.prune(gt)

    def looted_until(self, key, gt):
        """The game second the world's "looted" mark on that building ends, or None (none, or it ended)."""
        if not self.use_looted or key is None:
            return None
        row = self.db.execute("SELECT until_gt FROM world_looted WHERE key=? AND until_gt > ?", (key, gt)).fetchone()
        return row[0] if row is not None else None

    def sync_looted(self, npc, gt, lately=False):
        """Before a choice: its own places take the world's marks (a building it heard of after the line came).
        lately (a near NPC): also a house someone else ran off-screen in the last LATELY_H hours."""
        if not self.use_looted:
            return 0
        a = LOOT_AGAIN_H * 3600
        cur = self.db.execute(
            "UPDATE places SET looted_gt=(SELECT w.until_gt - ? FROM world_looted w WHERE w.key=places.key) "
            "WHERE npc=? AND key IN (SELECT key FROM world_looted WHERE until_gt > ?) AND (looted_gt IS NULL OR "
            "looted_gt < (SELECT w.until_gt - ? FROM world_looted w WHERE w.key=places.key))", (a, npc, gt, a))
        n = max(0, cur.rowcount)
        if lately and self.use_ledger:
            b = a - LATELY_H * 3600
            cur = self.db.execute(
                "UPDATE places SET looted_gt=(SELECT o.gt - ? FROM off_picked o WHERE o.key=places.key) "
                "WHERE npc=? AND key IN (SELECT key FROM off_picked WHERE gt > ? AND npc != ?) AND (looted_gt IS NULL "
                "OR looted_gt < (SELECT o.gt - ? FROM off_picked o WHERE o.key=places.key))",
                (b, npc, gt - LATELY_H * 3600, npc, b))
            n += max(0, cur.rowcount)
        if n > 0:
            self.db.commit()
        return n

    def looted_filter(self, npc, rec, ctx, opts, gt):
        """A near NPC: a LOOT aimed at a building someone emptied (or the ledger says is picked over or private)
        goes to the best place it knows that nobody did; with none known it loses LOOTED_COST. Sorted again."""
        if not self.use_looted:
            return opts
        alt, changed = None, False
        low = min(need(rec, "hunger"), need(rec, "thirst"))
        cost = LOOTED_COST * min(1.0, max(0.0, (low - CRITICAL) / 40.0))
        for o in opts:
            x, y = (o.p or {}).get("x"), (o.p or {}).get("y")
            if o.name != "LOOT" or num(x, None) is None or num(y, None) is None:
                continue
            st = self.target(npc, x, y, gt)
            if st not in BAD_TARGET and not (isinstance(st, int) and st > 0):
                continue                       # (an int: runs someone else made there off-screen lately)
            changed = True
            if alt is None:
                alt = self.mind.best_place(npc, rec, gt, "food", night(ctx.get("hour"))) or False
                ast = self.target(npc, alt[1]["x"], alt[1]["y"], gt) if alt else 0
                if alt and (ast in BAD_TARGET or (isinstance(ast, int) and ast > 0)):
                    alt = False
            if alt and (alt[1]["x"], alt[1]["y"]) != (x, y):
                pl = alt[1]
                o.p = dict(o.p, x=pl["x"], y=pl["y"], z=pl["z"] or 0)
                o.add("looted", -0.02 * min(5.0, pl["dist"] / 60))      # a longer walk, a little less worth it
                self.stats["retarget"] += 1
                log.debug("%s LOOT at %s,%s was emptied: to %s,%s instead", npc, x, y, pl["x"], pl["y"])
            else:
                o.add("looted", -cost)
                self.stats["looted_cost"] += 1
        if changed:
            opts.sort(key=lambda o: -o.score)
        return opts

    def prune(self, gt):
        self.db.execute("DELETE FROM world_looted WHERE until_gt < ?", (gt,))
        self.db.execute("DELETE FROM world_looted WHERE key IN (SELECT key FROM world_looted ORDER BY until_gt DESC "
                        "LIMIT -1 OFFSET ?)", (LEDGER_MAX,))
        self.db.execute("DELETE FROM off_picked WHERE gt < ?", (gt - LEDGER_KEEP_H * 3600,))
        self.db.execute("DELETE FROM off_picked WHERE key IN (SELECT key FROM off_picked ORDER BY gt DESC "
                        "LIMIT -1 OFFSET ?)", (LEDGER_MAX,))
        self.db.execute("DELETE FROM off_skip WHERE until_gt < ?", (gt,))

    def ledger(self, key, gt):
        """(n, found, gt, npc) of a house in the world ledger, or None (never looted off-screen, or forgotten)."""
        if not self.use_ledger:
            return None
        row = self.db.execute("SELECT n, found, gt, npc FROM off_picked WHERE key=?", (key,)).fetchone()
        if row is None or row[2] is None or gt - row[2] > LEDGER_KEEP_H * 3600:
            return None
        return row

    def skipped(self, npc, key, gt):
        return self.use_ledger and self.db.execute("SELECT 1 FROM off_skip WHERE key=? AND npc IN (?, '*') AND until_gt > ?",
                               (key, npc, gt)).fetchone() is not None

    def key_at(self, npc, x, y):
        """The building key of a LOOT point: the place (or house) it came from, else a ledger house within
        NEAR_TILES of its corner (a new direction's point has no key), else None."""
        for sql in ("SELECT key FROM places WHERE npc=? AND x=? AND y=? LIMIT 1",
                    "SELECT key FROM off_loot WHERE npc=? AND x=? AND y=? LIMIT 1"):
            row = self.db.execute(sql, (npc, x, y)).fetchone()
            if row is not None:
                return row[0]
        for table in ("off_picked", "world_looted"):
            row = self.db.execute("SELECT key FROM " + table + " WHERE abs(x-?)<? AND abs(y-?)<? "
                                  "ORDER BY ((x-?)*(x-?)+(y-?)*(y-?)) LIMIT 1",
                                  (x, NEAR_TILES, y, NEAR_TILES, x, x, y, y)).fetchone()
            if row is not None:
                return row[0]
        return None

    def target(self, npc, x, y, gt):
        """What the ledger says about a LOOT at (x, y): "picked", "skip", "looted" (someone emptied it within its
        keep hours), the runs someone else made there lately (1..PICKED_RUNS-1), or 0."""
        key = self.key_at(npc, x, y) if self.use_ledger or self.use_looted else None
        if key is None:
            return 0
        if self.looted_until(key, gt) is not None:
            return "looted"
        if not self.use_ledger:
            return 0
        if self.skipped(npc, key, gt):
            return "skip"
        row = self.ledger(key, gt)
        if row is None:
            return 0
        n, found, lgt, who = row
        if (n or 0) >= PICKED_RUNS or not found:
            return "picked"
        if who != npc and gt - lgt < LATELY_H * 3600:
            return n or 0
        return 0

    # ------------------------------------------------------------------ where to loot
    def known_house(self, npc, rec, gt):
        """A house it looted off-screen that still gave something and isn't picked over (by anyone, the ledger
        says): (row, score) or None."""
        ax, ay = home_xy(rec)
        best = None
        for key, x, y, n, found, ogt in self.db.execute(
                "SELECT key, x, y, n, found, gt FROM off_loot WHERE npc=?", (npc,)).fetchall():
            w = self.ledger(key, gt)
            if w is not None:
                # the house's own count from Lua, the newest line wins (someone may have been there after it)
                n = max(n or 0, w[0] or 0)
                if (w[2] or 0) >= (ogt or 0):
                    found = w[1]
            if (n or 0) >= PICKED_RUNS or not found or key == rec.get("homeKey") or self.skipped(npc, key, gt):
                continue
            dist = math.sqrt((x - ax) ** 2 + (y - ay) ** 2)
            heat = self.mind.route_heat(npc, ax, ay, x, y, gt)
            s = 0.8 - dist / 300 - 0.3 * heat - 0.15 * (n or 0)
            if best is None or s > best[1]:
                best = ({"x": x, "y": y, "z": 0, "heat": heat}, s)
        return best

    def picked(self, npc, x, y, gt=None):
        row = self.db.execute("SELECT n, found FROM off_loot WHERE npc=? AND abs(x-?)<8 AND abs(y-?)<8",
                              (npc, x, y)).fetchone()
        if row is not None and ((row[0] or 0) >= PICKED_RUNS or not row[1]):
            return True
        # the world ledger: someone else emptied the house there
        return gt is not None and self.target(npc, x, y, gt) in ("picked", "skip")

    def fresh(self, npc, rec, gt):
        """A new direction: the coolest of 8 points FRESH_TILES from home (Lua finds a building around it), none
        where the ledger says the house is picked over or private."""
        ax, ay = home_xy(rec)
        best = None
        for i in range(8):
            a = i * math.pi / 4
            x, y = int(ax + math.cos(a) * FRESH_TILES), int(ay + math.sin(a) * FRESH_TILES)
            if self.picked(npc, x, y, gt):
                continue
            heat = self.mind.route_heat(npc, ax, ay, x, y, gt)
            if best is None or heat < best[1]:
                best = ({"x": x, "y": y, "z": 0}, heat)
        return best

    # ------------------------------------------------------------------ the choice
    def choose(self, npc, rec, ctx, gt, snaps=None, rand=None):
        off = ctx.get("off") or {}
        # ctx.off isn't checked by protocol.check_ctx: a wrong type here (a word for a number, a string for the
        # list) is read as "not said" instead of failing the whole answer (engine audit 11-27)
        can = {c for c in off.get("can") if isinstance(c, str)} if isinstance(off.get("can"), list) else set()
        night = bool(off.get("night"))
        pressure = num(off.get("danger"), 1)
        hurt = bool(off.get("laidUp")) or num(off.get("hp"), 100) < 50
        out = bool(off.get("out")) or bool(off.get("travelling"))
        homeless = bool(off.get("homeless")) or rec.get("home") is None
        food, water = num(off.get("food"), 0), num(off.get("water"), 0)
        starving = food <= 0 and need(rec, "hunger") < CRITICAL
        # its supplies are the off-screen ones; where to loot: a house it knows, else a new direction
        rec = dict(rec, supplies=dict(rec.get("supplies") or {}, food=food, water=water))
        self.sync_looted(npc, gt)
        house = self.known_house(npc, rec, gt)
        fresh = None if house is not None else self.fresh(npc, rec, gt)
        target = house[0] if house is not None else (fresh[0] if fresh is not None else None)
        hod = off.get("hod")
        mctx = dict(ctx, hour=hod if num(hod, -1) >= 0 and hod < 24 else None, danger=0, atHome=not out and not homeless, loot=target)
        mctx.pop("far", None)
        _, opts = self.mind.choose(npc, rec, mctx, gt, snaps, rand)
        opts = [o for o in opts if o.name in can and o.offer is None]
        opts = self.ledger_filter(npc, opts, gt)
        for o in opts:
            if o.name == "LOOT" and o.src == "planner:LOOT":
                o.why = ("off_house", None) if house is not None else ("off_fresh", None)
                if house is not None:
                    o.add("memory", 0.15 * max(0.0, house[1]))
        if homeless and "CLAIM_HOME" in can and ctx.get("freeHouse") and not any(o.name == "CLAIM_HOME" for o in opts):
            fh = ctx["freeHouse"]
            opts.append(Option("CLAIM_HOME", {"x": fh["x"], "y": fh["y"], "z": fh.get("z") or 0}, base=0.7,
                               why=("move_out", {"when": 0}), src="off:homeless"))
        if "REST" in can and "REST" in intents.DEFS:
            opts.append(Option("REST", {}, base=0.05, src="off:stay"))
        elif "IDLE" in can and not any(o.name == "IDLE" for o in opts):
            # REST is an off-screen step, not an intent the bridge can send ("unknown intent REST": the question went
            # unanswered, sweep 11-20 engine #10): staying in is an IDLE
            opts.append(Option("IDLE", {"seconds": 60}, base=0.05, src="off:stay"))
        if out and not homeless and "GO_HOME" in can and not any(o.name == "GO_HOME" for o in opts):
            opts.append(Option("GO_HOME", {}, base=0.15, src="off:home"))
        for o in opts:
            if o.name == "LOOT":
                # nothing left at home: a run is what keeps it alive (the planner only sees its needs)
                o.add("stock", 0.2 * max(0, 2 - food) + 0.1 * max(0, 2 - water))
            if o.name in OUTSIDE:
                o.add("pressure", -0.25 * max(0.0, pressure - 1))
                if hurt:
                    o.add("hurt", -0.8)
                if night and not (o.name == "LOOT" and starving):
                    o.add("dark", -0.35)
            if o.name in STAY_IN:
                if hurt:
                    o.add("hurt", 0.5, ("off_hurt", None))
                if pressure >= 1.5:
                    o.add("pressure", 0.12 * pressure, ("off_crowd", None))
            if o.name == "GO_HOME" and out and (night or hurt or pressure >= 1.5):
                o.add("out", 0.45, ("off_dark", None) if night else ("off_hurt", None) if hurt else ("off_crowd", None))
            # a short plan: after a run, home and something to eat; home in the dark, then sleep
            if o.name == "LOOT" and not homeless:
                o.next = [{"name": "GO_HOME", "p": {}}] + ([{"name": "EAT", "p": {}}]
                                                          if "EAT" in can and need(rec, "hunger") < 60 else [])
            elif o.name == "GO_HOME" and night and "SLEEP" in can:
                o.next = [{"name": "SLEEP", "p": {}}]
            if o.next:
                o.next = [s for s in o.next if s.get("name") in can or "offer" in s][:2]
        if not opts:
            return None, []
        opts.sort(key=lambda o: -o.score)
        log.debug("%s off-screen: %r over %s", npc, opts[0], opts[1:3])
        return opts[0], opts

    def ledger_filter(self, npc, opts, gt):
        """No LOOT to a house the ledger says is picked over or private; one someone else looted lately is worth a
        little less. The planner's own LOOT lost 0.2 to the mind's pick (mind._food): it gets that back when the
        mind's pick goes."""
        kept, dropped_mind = [], False
        for o in opts:
            x, y = (o.p or {}).get("x"), (o.p or {}).get("y")
            if o.name == "LOOT" and num(x, None) is not None and num(y, None) is not None:
                st = self.target(npc, x, y, gt)
                if st in BAD_TARGET:
                    self.stats["dropped"] += 1
                    dropped_mind = dropped_mind or o.src != "planner:LOOT"
                    log.debug("%s off-screen: no LOOT at %s,%s (%s)", npc, x, y, st)
                    continue
                if st and o.src != "planner:LOOT":          # the planner's target scored its runs already
                    self.stats["lately"] += 1
                    o.add("picked", -LATELY_COST * st)
            kept.append(o)
        if dropped_mind:
            for o in kept:
                if o.src == "planner:LOOT":
                    o.add("ledger", 0.2)
        return kept


def num(v, default):
    """v when it is a finite number, else default"""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else default


def _float(v):
    """'24' / '24.0' -> 24.0, anything else -> None."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def key_xy(key):
    """'1020,1000' (a building key: its corner) -> (1020.0, 1000.0), anything else -> None."""
    if not isinstance(key, str) or key.count(",") != 1:
        return None
    xs = key.split(",")
    try:
        x, y = float(xs[0]), float(xs[1])
    except ValueError:
        return None
    return (x, y) if math.isfinite(x) and math.isfinite(y) else None


def home_xy(rec):
    h = rec.get("home") or {}
    return (h.get("x") if h.get("x") is not None else rec.get("x") or 0,
            h.get("y") if h.get("y") is not None else rec.get("y") or 0)


def facts(text):
    """'key=10,20 n=3 f=2 w=1 m=0' -> {key: '10,20', n: '3', ...} (strings)."""
    out = {}
    for p in str(text or "").split():
        if "=" in p:
            k, v = p.split("=", 1)
            out[k] = v
    return out


# ====================================================================== traffic on real roads (build 22)
# docs/TRAFFIC_2026-11-27.md. ZNS_Traffic keeps far cars as ledger rows (no body, no physics); each one asks the engine
# for its way once ("traffic" event "ask id=T5 from=x,y to=x,y", npc TRAFFIC_NPC) and gets the road graph's route as
# a call ("traffic": {id, wp = {"x,y", ...}, more}) that the ledger row then follows. The graph is the roads real
# players drive (models/roads.json from tools/make_road_graph.py, the same cells ZNS_Traffic reads for its own walk
# when the engine is not there) plus what Lua saw of loaded roads ("roads" events "n=nx:ny:mask;...", kept in SQLite).
ROAD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "roads.json")
ROAD_DIRS = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))   # = ZNS_Roads R.DIRS
ROUTE_MAX_NODES = 8000     # A* nodes looked at per route at most (a few ms); past it: no route, Lua's own walk
ROUTE_WPS = 14             # waypoints per answer (a call's list holds 16 at most); "more" = ask again from the last
ROUTE_NEAR = 4             # nodes around a point looked at for the nearest road node
ROUTE_CACHE = 128          # routes kept (start node, goal node) -> nodes
ROUTE_BEND = 0.8           # nodes: a run of nodes this close to a straight line is one segment
ROUTE_SEG_MAX = 24         # nodes in one segment at most
LEARN_CAP = 30000          # road nodes learned from Lua kept at most
TRAFFIC_NPC = "~traffic"   # = ZNS_Traffic TF.BRIDGE_ID


class Roads:
    """The road graph: nodes of `node` tiles, each with an 8-way link mask (bit i = joined toward ROAD_DIRS[i])."""

    def __init__(self, db=None, path=ROAD_FILE):
        self.db = db
        self.node = 32
        self.masks = {}
        self.cache = {}
        self.learned = 0
        self.stats = {"routes": 0, "failed": 0, "cached": 0, "learned": 0, "far": 0}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.node = int(data.get("node") or 32)
            for k, m in (data.get("nodes") or {}).items():
                xy = key_xy(k)
                if xy is not None and isinstance(m, int):
                    self.masks[(int(xy[0]), int(xy[1]))] = m & 255
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.warning("traffic: no road graph (%s): far cars use Lua's own road walk", e)
        if db is not None:
            db.executescript("CREATE TABLE IF NOT EXISTS road_learned (nx INTEGER NOT NULL, ny INTEGER NOT NULL, "
                             "mask INTEGER NOT NULL, PRIMARY KEY (nx, ny));")
            for nx, ny, m in db.execute("SELECT nx, ny, mask FROM road_learned"):
                self.masks[(nx, ny)] = self.masks.get((nx, ny), 0) | (m & 255)
                self.learned += 1

    def node_of(self, x, y):
        return int(math.floor(x / self.node)), int(math.floor(y / self.node))

    def centre(self, n):
        return n[0] * self.node + self.node // 2, n[1] * self.node + self.node // 2

    def nearest(self, x, y):
        """The road node nearest (x, y) within ROUTE_NEAR nodes, or None."""
        c = self.node_of(x, y)
        if self.masks.get(c):
            return c
        best, bd = None, None
        for r in range(1, ROUTE_NEAR + 1):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    n = (c[0] + dx, c[1] + dy)
                    if self.masks.get(n):
                        d = dx * dx + dy * dy
                        if bd is None or d < bd:
                            best, bd = n, d
            if best is not None:
                return best
        return None

    def path(self, s, g):
        """Road nodes from s to g (A*, octile), or None."""
        key = (s, g)
        if key in self.cache:
            self.stats["cached"] += 1
            return self.cache[key]
        gx, gy = g

        def h(n):
            dx, dy = abs(n[0] - gx), abs(n[1] - gy)
            return max(dx, dy) + 0.4142 * min(dx, dy)

        openh = [(h(s), 0.0, s)]
        came, gs, closed = {}, {s: 0.0}, set()
        found = None
        while openh and len(closed) < ROUTE_MAX_NODES:
            _, gc, n = heapq.heappop(openh)
            if n in closed:
                continue
            closed.add(n)
            if n == g:
                found = n
                break
            m = self.masks.get(n, 0)
            for i, (dx, dy) in enumerate(ROAD_DIRS):
                if not m & (1 << i):
                    continue
                nb = (n[0] + dx, n[1] + dy)
                if nb in closed or not self.masks.get(nb):
                    continue
                ng = gc + (1.4142 if i >= 4 else 1.0)
                if ng < gs.get(nb, 1e18):
                    gs[nb] = ng
                    came[nb] = n
                    heapq.heappush(openh, (ng + h(nb), ng, nb))
        out = None
        if found is not None:
            out = [found]
            while out[-1] in came:
                out.append(came[out[-1]])
            out.reverse()
        if len(self.cache) >= ROUTE_CACHE:
            self.cache.clear()
        self.cache[key] = out
        return out

    def simplify(self, nodes):
        """The nodes pulled into straight segments: the turning points and the end (not the start)."""
        out, i = [], 0
        while i < len(nodes) - 1:
            j = i + 1
            while j + 1 < len(nodes) and j + 1 - i <= ROUTE_SEG_MAX and self._straight(nodes, i, j + 1):
                j += 1
            out.append(nodes[j])
            i = j
        return out

    @staticmethod
    def _straight(nodes, i, j):
        ax, ay = nodes[i]
        bx, by = nodes[j]
        lx, ly = bx - ax, by - ay
        ln = math.hypot(lx, ly) or 1.0
        for k in range(i + 1, j):
            px, py = nodes[k]
            if abs((px - ax) * ly - (py - ay) * lx) / ln > ROUTE_BEND:
                return False
        return True

    def route(self, sx, sy, gx, gy):
        """(["x,y", ...] at most ROUTE_WPS waypoints in tiles, more) or (None, False) when the roads don't join."""
        s, g = self.nearest(sx, sy), self.nearest(gx, gy)
        if s is None or g is None:
            self.stats["failed"] += 1
            return None, False
        nodes = self.path(s, g)
        if not nodes:
            self.stats["failed"] += 1
            return None, False
        self.stats["routes"] += 1
        wps = self.simplify(nodes) if len(nodes) > 1 else [nodes[0]]
        more = len(wps) > ROUTE_WPS
        return ["%d,%d" % self.centre(n) for n in wps[:ROUTE_WPS]], more

    def learn(self, text):
        """"n=nx:ny:mask;nx:ny:mask": road nodes Lua drove on loaded squares (both ends of each link get it)."""
        f = facts(text)
        added = 0
        for part in str(f.get("n") or "").split(";")[:64]:
            p = part.split(":")
            if len(p) != 3 or not all(q.lstrip("-").isdigit() for q in p):
                continue
            n, m = (int(p[0]), int(p[1])), int(p[2]) & 255
            if abs(n[0]) > 100000 or abs(n[1]) > 100000:
                continue
            for i, (dx, dy) in enumerate(ROAD_DIRS):
                if m & (1 << i):
                    nb = (n[0] + dx, n[1] + dy)
                    back = ROAD_DIRS.index((-dx, -dy))
                    added += self._add(nb, 1 << back)
            added += self._add(n, m)
        if added:
            self.cache.clear()
            self.stats["learned"] += added
            if self.db is not None:
                self.db.commit()
        return added

    def _add(self, n, bits):
        old = self.masks.get(n, 0)
        new = old | bits
        if new == old or (self.learned >= LEARN_CAP and n not in self.masks):
            return 0
        self.masks[n] = new
        if self.db is not None:
            self.db.execute("INSERT INTO road_learned (nx, ny, mask) VALUES (?, ?, ?) ON CONFLICT(nx, ny) DO UPDATE "
                            "SET mask = road_learned.mask | excluded.mask", (n[0], n[1], bits))
        self.learned += 1
        return 1


def traffic_answer(roads, text):
    """A "traffic" line from ZNS_Traffic: "ask id=T5 from=x,y to=x,y" -> the call's args, "roads n=..." -> None."""
    t = str(text or "")
    if t.startswith("roads"):
        roads.learn(t)
        return None
    if not t.startswith("ask"):
        return None
    f = facts(t)
    cid, a, b = f.get("id"), key_xy(f.get("from")), key_xy(f.get("to"))
    if not isinstance(cid, str) or not cid or len(cid) > 32 or a is None or b is None:
        return None
    if math.hypot(b[0] - a[0], b[1] - a[1]) > 20000:
        roads.stats["far"] += 1
        return {"id": cid, "none": True}
    wps, more = roads.route(a[0], a[1], b[0], b[1])
    if not wps:
        return {"id": cid, "none": True}
    return {"id": cid, "wp": wps, "more": bool(more)}


# ====================================================================== the sleep catch-up (beyond-idea 6)
# docs/SLEEP_CATCHUP_2026-11-27.md. While every player sleeps, or the server sat empty, ZNS_CatchUp asks for the
# hours that passed in slices ("catchup" event "ask id=<n> from=<h> to=<h>", npc CATCHUP_NPC, h = world age hours).
# The engine plays those hours over its own ledger of the far survivors it knows (their last snapshots: stock, health,
# home, community, who they like and hate) and finds what groups did together: joint supply runs to real buildings it
# knows (not emptied, not picked over), trades between people of two groups who know each other, fights between people
# who hate each other, a loner moving to a friend's town. Each is a call "catchup" {id, k, a, b, ...}; Lua checks it
# against the live world and only what it could really do happens (and becomes News, Radio and Gossip). Then
# {id, k = "done", to}. Bounded: CU_STEPS_PER_TURN game hours per engine turn, CU_ACTS_PER_STEP finds per hour,
# CU_OUT_PER_SLICE per slice, CU_ACTORS_MAX people looked at, CU_JOBS slices waiting.
CATCHUP_NPC = "~world"     # = ZNS_CatchUp CU.BRIDGE_ID
CU_STEPS_PER_TURN = 2
CU_ACTS_PER_STEP = 3
CU_LOOK_PER_STEP = 24      # people looked at per hour for something to do
CU_OUT_PER_SLICE = 12      # = ZNS_OffLifeData CU.OUT_PER_SLICE
CU_SLICE_MAX_H = 24        # = ZNS_OffLifeData CU.SLICE_H (a longer ask is cut to this)
CU_ACTORS_MAX = 300
CU_JOBS = 4
CU_FOOD_H = 3 / 24         # food and water a person uses an hour (ZNS_OffScreen: about 3 meals, 4 drinks a day)
CU_WATER_H = 4 / 24
CU_RUN_LOW = 4             # food + water under this: a supply run is worth it (= ZNS_OffScreen O.LOW_STOCK)
CU_RUN_PER_H = 0.35        # a day hour, for a pair low on stock (= O.LOOT_CHANCE)
CU_RUN_TILES = 80          # the partner lives this close
CU_RUN_GIVES = 2           # food and water the ledger counts per person after a run (Lua rolls the real amounts)
CU_TRADE_SPARE = 3         # has this many of one thing, 1 or less of the other
CU_TRADE_PER_H = 0.25
CU_TRADE_TILES = 300
CU_CLASH_PER_H = 0.03
CU_CLASH_TILES = 200
CU_CLASH_LIKING = -30      # Lua's liking (-100..100) one holds for the other
CU_CLASH_OPINION = -0.35   # or the engine's opinion (mind.py, -1..1), when it is sure of it
CU_DEATH_SHARE = 0.15      # a fight that kills the one who lost (Lua never kills someone tied to a player)
CU_MOVE_PER_DAY = 0.05
CU_MOVE_TILES = 150
CU_FRIEND_LIKING = 25
# Living World C2/C3 (12-14, docs/LANE_LWS3_2026-12-14.md): with Lua's "causes=1" (npcSocialLife on) the trades and
# clashes come from causes, never the coins above. Mirrors ZNS_CauseRules (tested against it).
CU_TRADE_FAM, CU_TRADE_TRUST = 10, 5     # = CR.TRADE_FAM / TRADE_TRUST
CU_TRADE_DANGER, CU_TRADE_BRAVE = 1.2, 1.0   # = CR.TRADE_PRESSURE / TRADE_BRAVE_PRESSURE (the walk's danger)
CU_CLASH_FEAR, CU_CLASH_BRAVERY = 15, 30  # = CR.CLASH_FEAR / CLASH_BRAVERY
CU_CLASH_WRONG = -60                     # = CR.CLASH_WRONG_LIKING
CU_CLASH_GAP_H = 96                      # = CR.CLASH_GAP_H (rel.cx = the hour they last fought)
CU_WEAPON, CU_SKILL_MUL = 20, 3          # = CR.WEAPON / SKILL_MUL
CU_SKILLS = ("Axe", "LongBlade", "ShortBlade", "Blunt", "SmallBlunt", "Spear", "Strength", "Fitness")
CU_WOUND = ((40, "laceration", 35), (15, "laceration", 20), (0, "bruise", 10))   # = CR.WOUND
CU_WOUND_ARMED = 1.5


def cu_fight_score(e):
    """= ZNS_CauseRules CR.fightScore: health, bravery, its best fighting skill, a weapon."""
    rec = e.get("rec") or {}
    sk = rec.get("skills") if isinstance(rec.get("skills"), dict) else {}
    best = min(10, max([num(sk.get(k), 0) for k in CU_SKILLS] + [0]))
    fight = rec.get("fight") if isinstance(rec.get("fight"), dict) else {}
    return e["hp"] + e["brave"] / 2 + best * CU_SKILL_MUL + (CU_WEAPON if fight.get("weapon") else 0)


def cu_wound(margin, armed):
    """= CR.clashWound: the loser's wound from the fight's margin. (kind, damage)"""
    for at, kind, dmg in CU_WOUND:
        if margin >= at:
            return kind, int(math.floor(dmg * (CU_WOUND_ARMED if armed else 1) + 0.5))
    return "bruise", 10


def _group(e):
    return e["comm"] or ("h:" + e["hkey"] if e["hkey"] else "n:" + e["npc"])


def _d2(a, b):
    return (a["hx"] - b["hx"]) ** 2 + (a["hy"] - b["hy"]) ** 2


class CatchUp:
    def __init__(self, off):
        self.off = off
        self.mind = off.mind
        self.jobs = []
        self.stats = {"slices": 0, "hours": 0.0, "runs": 0, "trades": 0, "clashes": 0, "moves": 0, "dropped": 0}

    # ------------------------------------------------------------------ Lua asks
    def on_ask(self, text, snaps, gt):
        f = facts(text)
        a, b = num(_float(f.get("from")), None), num(_float(f.get("to")), None)
        cid = f.get("id")
        if a is None or b is None or b <= a or not isinstance(cid, str) or not cid.isdigit():
            return False
        b = min(b, a + CU_SLICE_MAX_H)
        if len(self.jobs) >= CU_JOBS:
            self.jobs.pop(0)
            self.stats["dropped"] += 1
        self.jobs.append({"id": int(cid), "from": a, "to": b, "cur": a, "sent": 0, "gt": gt,
                          "rng": random.Random("%s:%.1f" % (cid, a)), "led": self.ledger(snaps), "pairs": set(),
                          "causes": f.get("causes") == "1"})
        self.stats["slices"] += 1
        return True

    def ledger(self, snaps):
        """The far survivors with a home, from their last snapshots: what the slice plays with."""
        out = {}
        for npc in sorted(snaps)[:CU_ACTORS_MAX * 4]:
            rec, ctx = snaps[npc][0], snaps[npc][1] or {}
            home = rec.get("home") if isinstance(rec.get("home"), dict) else None
            if rec.get("kind") != "survivor" or rec.get("alive") is False or not ctx.get("far") or home is None:
                continue
            hx, hy = num(home.get("x"), None), num(home.get("y"), None)
            if hx is None or hy is None:
                continue
            sup = rec.get("supplies") if isinstance(rec.get("supplies"), dict) else {}
            off = ctx.get("off") if isinstance(ctx.get("off"), dict) else {}
            tr = rec.get("traits") if isinstance(rec.get("traits"), dict) else {}
            out[npc] = {"npc": npc, "hx": hx, "hy": hy, "comm": rec.get("comm") if isinstance(rec.get("comm"), str) else None,
                        "hkey": rec.get("homeKey") if isinstance(rec.get("homeKey"), str) else None,
                        "food": num(off.get("food"), num(sup.get("food"), 0)),
                        "water": num(off.get("water"), num(sup.get("water"), 0)),
                        "hp": num(rec.get("hp"), 100), "brave": num(tr.get("bravery"), 50),
                        "danger": num(off.get("danger"), 1.0),
                        "rel": dict(rec["rel"]) if isinstance(rec.get("rel"), dict) else {}, "rec": rec}
            if len(out) >= CU_ACTORS_MAX:
                break
        return out

    # ------------------------------------------------------------------ the engine's turns
    def tick(self):
        """One engine turn: a few game hours of the oldest slice. Returns the calls' args to send."""
        if not self.jobs:
            return []
        job = self.jobs[0]
        out = []
        for _ in range(CU_STEPS_PER_TURN):
            if job["cur"] >= job["to"] - 1e-6:
                break
            dh = min(1.0, job["to"] - job["cur"])
            job["cur"] += dh
            self.stats["hours"] += dh
            out += self.step(job, job["cur"], dh)
        if job["cur"] >= job["to"] - 1e-6:
            out.append({"id": job["id"], "k": "done", "to": round(job["to"], 1), "n": job["sent"]})
            self.jobs.pop(0)
        return out

    def step(self, job, h, dh):
        led = job["led"]
        for e in led.values():
            e["food"] = max(0.0, e["food"] - CU_FOOD_H * dh)
            e["water"] = max(0.0, e["water"] - CU_WATER_H * dh)
        if job["sent"] >= CU_OUT_PER_SLICE or not led:
            return []
        hod = (h + 7) % 24                     # world age hour 0 is 07:00 (ZNS_OffScreen.hourOfDay)
        day = 6 <= hod < 21
        rng = job["rng"]
        ids = sorted(led)
        out, used = [], set()
        gt = h * 3600
        for a in rng.sample(ids, min(CU_LOOK_PER_STEP, len(ids))):
            if len(out) >= CU_ACTS_PER_STEP or job["sent"] + len(out) >= CU_OUT_PER_SLICE:
                break
            if a in used or a not in led:
                continue
            o = (day and self.try_run(job, a, h, dh, gt, used)) or self.try_trade(job, a, h, dh, used) or \
                self.try_clash(job, a, h, dh, gt, used) or self.try_move(job, a, h, dh, used)
            if o:
                o["id"], o["h"] = job["id"], round(h, 1)
                used.update(x for x in (o.get("a"), o.get("b")) if x)
                job["pairs"].add(frozenset((o.get("a"), o.get("b"))))
                out.append(o)
        job["sent"] += len(out)
        return out

    def partners(self, job, e, tiles, used, same_group):
        g, r2 = _group(e), tiles * tiles
        for o in job["led"].values():
            if o is e or o["npc"] in used or frozenset((e["npc"], o["npc"])) in job["pairs"]:
                continue
            if (_group(o) == g) != same_group or _d2(e, o) > r2:
                continue
            yield o

    @staticmethod
    def rel(a, b, field):
        r = a["rel"].get(b["npc"])
        return num(r.get(field), 0) if isinstance(r, dict) else 0

    def try_run(self, job, a, h, dh, gt, used):
        """Two of one group, low on stock: a supply run together to a real building the lead knows."""
        e = job["led"][a]
        if e["food"] + e["water"] >= CU_RUN_LOW or e["hp"] < 50 or job["rng"].random() >= CU_RUN_PER_H * dh:
            return None
        mate = next((o for o in self.partners(job, e, CU_RUN_TILES, used, True) if o["hp"] >= 50), None)
        if mate is None:
            return None
        rec = dict(e["rec"], x=e["hx"], y=e["hy"], supplies={"food": e["food"], "water": e["water"]})
        place = None
        if self.off.use_looted or self.off.use_ledger:
            self.off.sync_looted(a, gt)
        best = self.mind.best_place(a, rec, gt, "food", False)
        if best is not None and self.off.target(a, best[1]["x"], best[1]["y"], gt) not in BAD_TARGET:
            place = best[1]
        if place is None:
            fr = self.off.fresh(a, rec, gt)
            place = fr[0] if fr is not None else None
        if place is None:
            return None
        for p in (e, mate):
            p["food"] += CU_RUN_GIVES
            p["water"] += CU_RUN_GIVES
        self.stats["runs"] += 1
        return {"k": "run", "a": a, "b": mate["npc"], "x": int(place["x"]), "y": int(place["y"])}

    def try_trade(self, job, a, h, dh, used):
        """Plenty of one thing and none of the other: a swap with someone of another group it knows."""
        e = job["led"][a]
        if e["food"] >= CU_TRADE_SPARE and e["water"] <= 1:
            give, get = "food", "water"
        elif e["water"] >= CU_TRADE_SPARE and e["food"] <= 1:
            give, get = "water", "food"
        else:
            return None
        causes = job.get("causes")
        if not causes and job["rng"].random() >= CU_TRADE_PER_H * dh:
            return None
        for o in self.partners(job, e, CU_TRADE_TILES, used, False):
            knows = self.rel(e, o, "familiarity") > 0 or self.rel(o, e, "familiarity") > 0
            liked = min(self.rel(e, o, "liking"), self.rel(o, e, "liking")) >= 0
            if causes:
                # C2 from causes (= CR.tradeOk): they know each other well enough, trust a little, the walk is safe
                knows = max(self.rel(e, o, "familiarity"), self.rel(o, e, "familiarity")) >= CU_TRADE_FAM and \
                    max(self.rel(e, o, "trust"), self.rel(o, e, "trust")) >= CU_TRADE_TRUST and \
                    e["danger"] <= CU_TRADE_DANGER + CU_TRADE_BRAVE * e["brave"] / 100
            if not knows or not liked or o[get] < CU_TRADE_SPARE or o[give] > 1:
                continue
            n = int(min(2, e[give] - 1))
            m = int(min(2, o[get] - 1))
            if n < 1 or m < 1:
                continue
            e[give], o[give] = e[give] - n, o[give] + n
            o[get], e[get] = o[get] - m, e[get] + m
            self.stats["trades"] += 1
            return {"k": "trade", "a": a, "b": o["npc"], "give": give, "n": n, "get": get, "m": m}
        return None

    def try_clash(self, job, a, h, dh, gt, used):
        """Two people of two groups, one of whom hates the other: a fight. Who loses, and whether it kills."""
        e = job["led"][a]
        rng = job["rng"]
        if job.get("causes"):
            return self.try_clash_cause(job, a, h, used)
        if rng.random() >= CU_CLASH_PER_H * dh:
            return None
        for o in self.partners(job, e, CU_CLASH_TILES, used, False):
            hate = min(self.rel(e, o, "liking"), self.rel(o, e, "liking")) <= CU_CLASH_LIKING
            if not hate:
                t, sure, _ = self.mind.opinion(a, o["npc"], gt, e["rec"])
                hate = sure > 0.3 and t <= CU_CLASH_OPINION
            if not hate:
                continue
            sa = e["hp"] + e["brave"] / 2 + rng.random() * 40
            sb = o["hp"] + o["brave"] / 2 + rng.random() * 40
            lose = o if sa >= sb else e
            dead = rng.random() < CU_DEATH_SHARE
            if dead:
                job["led"].pop(lose["npc"], None)
            else:
                lose["hp"] = max(0, lose["hp"] - 30)
            self.stats["clashes"] += 1
            return {"k": "clash", "a": a, "b": o["npc"], "x": int((e["hx"] + o["hx"]) / 2),
                    "y": int((e["hy"] + o["hy"]) / 2), "loser": lose["npc"], "dead": dead}
        return None

    def try_clash_cause(self, job, a, h, used):
        """C3 from causes (= ZNS_OffLife OL.cuClashCause): a reason to cross (both short, or a grave wrong), the one with
        the grudge brave and not afraid, not within CU_CLASH_GAP_H of their last fight; the fight by health, weapon,
        skill and bravery. Nobody dies here: Lua wounds the loser (wk, wd) and ZNS_Health decides."""
        e = job["led"][a]
        for o in self.partners(job, e, CU_CLASH_TILES, used, False):
            short = e["food"] + e["water"] < CU_RUN_LOW and o["food"] + o["water"] < CU_RUN_LOW
            starter = None
            for v, w in ((e, o), (o, e)):
                r = v["rel"].get(w["npc"])
                r = r if isinstance(r, dict) else {}
                li = num(r.get("liking"), 0)
                cx = num(r.get("cx"), None)
                if not r or li > CU_CLASH_LIKING or not (short or li <= CU_CLASH_WRONG):
                    continue
                if (cx is not None and h - cx < CU_CLASH_GAP_H) or num(r.get("fear"), 0) >= CU_CLASH_FEAR or \
                        v["brave"] < CU_CLASH_BRAVERY:
                    continue
                key = (li * 1000 - v["brave"], v["npc"])
                if starter is None or key < starter[0]:
                    starter = (key, v)
            if starter is None:
                continue
            sa, sb = cu_fight_score(e), cu_fight_score(o)
            win, lose = (e, o) if (sa > sb or (sa == sb and e["npc"] < o["npc"])) else (o, e)
            fight = (win.get("rec") or {}).get("fight")
            wk, wd = cu_wound(abs(sa - sb), isinstance(fight, dict) and bool(fight.get("weapon")))
            lose["hp"] = max(0, lose["hp"] - wd)
            for v, w in ((e, o), (o, e)):          # the ledger remembers the fight for the rest of the slice
                r = v["rel"].get(w["npc"])
                if isinstance(r, dict):
                    v["rel"][w["npc"]] = dict(r, cx=int(h))
            self.stats["clashes"] += 1
            return {"k": "clash", "a": a, "b": o["npc"], "x": int((e["hx"] + o["hx"]) / 2),
                    "y": int((e["hy"] + o["hy"]) / 2), "loser": lose["npc"], "dead": False, "wk": wk, "wd": wd}
        return None

    def try_move(self, job, a, h, dh, used):
        """A loner with a good friend in a town farther off: it moves near them."""
        e = job["led"][a]
        if e["comm"] is not None or job["rng"].random() >= CU_MOVE_PER_DAY / 24 * dh:
            return None
        for o in job["led"].values():
            if o is e or o["comm"] is None or o["npc"] in used or _d2(e, o) < CU_MOVE_TILES ** 2:
                continue
            if self.rel(e, o, "liking") >= CU_FRIEND_LIKING and self.rel(e, o, "familiarity") >= 15:
                e["hx"], e["hy"], e["comm"] = o["hx"], o["hy"], o["comm"]
                self.stats["moves"] += 1
                return {"k": "move", "a": a, "b": o["npc"], "x": int(o["hx"]), "y": int(o["hy"])}
        return None


class World:
    """The engine's answers about the world, not one NPC: traffic routes and the sleep catch-up. Brain hands it the
    events of kind traffic / roads / catchup and calls tick() once a turn; both return (target, fn, args) to send."""

    def __init__(self, off):
        self.roads = Roads(off.db)
        self.catchup = CatchUp(off)

    def on_event(self, kind, text, snaps, gt):
        if kind in ("traffic", "roads"):
            args = traffic_answer(self.roads, text if kind == "traffic" else "roads " + str(text or ""))
            return [(TRAFFIC_NPC, "traffic", args)] if args is not None else []
        if kind == "catchup" and str(text or "").startswith("ask"):
            self.catchup.on_ask(text, snaps, gt)
        return []

    def tick(self):
        return [(CATCHUP_NPC, "catchup", a) for a in self.catchup.tick()]
