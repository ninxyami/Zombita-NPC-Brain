"""The engine's own thinking (layer 1 of docs/PYTHON_THINKS_PLAN_2026-11-03.md section 3). No key, no internet.

What each NPC keeps in its head, in the same SQLite file as its memory (memory.py), fair senses only (what it saw,
heard, or was told; Lua's senses decide that):
- places    every building it has seen (the room kinds, when it emptied it, how its trips there went)
- heat      where zombies gather: 10-tile squares from its sightings and fights, fading over days
- evidence  what it saw people do (opinions with reasons: trust and how sure it is)
- promises  both ways, with due times
- goals     intentions that outlast one decision (a food run at dawn, stocking up for winter)

How it chooses (`Mind.choose`): every option gets a score with its parts kept (what it gives, the risk, the cost,
the social side). The options are the planner's actions (planner.py: needs, routine, weather, wants), the Lua
advisers' ideas (ctx.offers), and its own: a food run to the best place it knows, waiting for daylight, stocking
up, keeping a promise, helping a friend, moving out. The best one wins; its main reason goes to Lua as `why`
(a key for Nin's lines why.<key> in dialogue/engine_why.txt). Close calls are marked: later a model may weigh them.
"""

import logging
import math

from . import planner
from . import protocol

log = logging.getLogger("zns_brain.mind")

# option sources (lane L5 12-13: the hook Living World S1/S2/P2 plug into instead of editing Mind.choose). Each is
# fn(mind, npc, rec, ctx, gt, snaps) -> a list of option dicts:
#   {"name": intent name (required), "p": params dict, "who": a person (goes into p.who), "score": the base score
#    (required), "why": (key, vars) for Nin's why.<key> lines or None, "src": a label (default "source:<id>"),
#    "exempt": True for survival (the variety rule then leaves it alone), "x"/"y": where it takes the NPC}
# A source that raises is logged and skipped; the others and the planner go on.
SOURCES = []


def add_source(source_id, fn):
    """Register (or replace, same id) an option source; see SOURCES."""
    for i, (sid, _f) in enumerate(SOURCES):
        if sid == source_id:
            SOURCES[i] = (source_id, fn)
            return
    SOURCES.append((source_id, fn))


def remove_source(source_id):
    SOURCES[:] = [(sid, f) for sid, f in SOURCES if sid != source_id]

CELL = 10                    # tiles per heat square
HEAT_HALF_H = 48             # zombie heat halves every 2 game days
HEAT_SPOT = 1.0              # one remembered danger spot
HEAT_HURT = 2.0              # hurt by a zombie there
HEAT_HOT = 1.5               # a square this hot (or a route through one) counts as "where they gather"
TRUST_HALF_H = 24 * 10       # what someone did fades over 10 game days
CRITICAL = 20                # a need under this is serious
NIGHT_FROM, NIGHT_TO = 21, 6
LOOT_AGAIN_H = 72            # a building it emptied: not worth another trip for 3 game days
CHECKIN_NOTE_IMP = 0.6       # a check-in answer kept as a note (lane TALK build 9): above chat, below "won't forget"
LOOT_FAILED_H = 6            # a trip there that failed (no way in, cut off): not picked again for this long
# forgetting the mind's own tables (Mind.forget, once a game hour): before 11-27 every sighting, heat square, deed,
# promise and fact stayed for good (sweep 11-20 engine #22)
SPOT_KEEP_H = 24 * 7         # danger spots seen (they only stop the same spot heating twice)
HEAT_FORGET = 0.05           # a heat square faded under this is gone
EVIDENCE_FORGET = 0.05       # a deed faded under this (TRUST_HALF_H) is gone (a lesson stays until the next review)
CLOSED_KEEP_H = 24 * 30      # kept / broken / void promises, expired goals, fact stamps: kept this long
WINTER_DAYS = 10             # food it wants in stock before the cold (days of eating)
FOOD_PER_DAY = 2             # supplies.food used per game day (planner EAT uses 1, about twice a day)
CLOSE = 0.10                 # two options within 10% of each other: a close call
BREAKINS_MOVE = 3            # zombies at home this many times in a week: the house isn't good
FRIEND_LIKING = 40
FRIEND_RANGE = 80
SATED = {"planner:EAT": "hunger", "planner:DRINK": "thirst", "planner:COOK": "hunger", "planner:WASH": "hygiene"}
SATED_AT = 92                # a need this full: nothing to gain from the action that fills it
STOCKED = 4                  # food and water each at least this: the planner's LOOT (it scores hunger and thirst the
STOCKED_KEEP = 0.4           # stock already covers) keeps this share of what it gives (11-27 sim: 9 food, 9 water,
                             # thirst 51, and it went looting over DRINK, again and again)
CANT_H = 24                  # something it couldn't do ("no knife", "no weapon"): not tried again for a game day
LEARN_GAP_H = 20             # at most one learning session a game day
GIVE_KIND = {"meds": "medicine", "food": "food", "water": "water", "tools": "tool", "weapons": "ammo",
             "fuel": "tool"}  # a promise's kind -> the kind word ZNS_BodyActs matches in its stock
SKILL_WORDS = {"firstAid": "first aid", "mechanics": "mechanics", "carpentry": "carpentry", "cooking": "cooking",
               "farming": "farming", "shooting": "shooting", "fighting": "fighting", "tailoring": "tailoring",
               "fishing": "fishing", "trapping": "trapping", "foraging": "foraging", "electrical": "electrics",
               "animals": "animal care", "sneaking": "sneaking", "butchering": "butchering"}

FOOD_KINDS = {"kitchen": "kitchen", "grocery": "grocery", "gigamart": "grocery", "zippeestore": "store",
              "conveniencestore": "store", "generalstore": "store", "restaurant": "restaurant", "dining": "restaurant",
              "cafe": "restaurant", "bakery": "restaurant", "pizzawhirled": "restaurant", "spiffo": "restaurant",
              "butcher": "store", "liquorstore": "store", "gasstore": "gas station", "pantry": "kitchen",
              "kitchen_crepe": "restaurant", "farmstorage": "store"}
MEDS_KINDS = {"pharmacy": "pharmacy", "pharmacystorage": "pharmacy", "medclinic": "pharmacy", "medical": "pharmacy",
              "hospitalroom": "pharmacy", "bathroom": "bathroom"}


def d2(ax, ay, bx, by):
    dx, dy = ax - bx, ay - by
    return dx * dx + dy * dy


def night(hour):
    return hour is not None and (hour >= NIGHT_FROM or hour < NIGHT_TO)


def hours_to_dawn(hour):
    return (NIGHT_TO - hour) % 24 if hour is not None else 0


def need(rec, k):
    v = (rec.get("needs") or {}).get(k)
    return 100 if v is None else v


def kitchen_food(rec):
    """Food in its own kitchen (F2 daily life, rec.daily.food): it can COOK from it at home without carrying any."""
    d = rec.get("daily") or {}
    v = d.get("food") if rec.get("home") else None
    return v if isinstance(v, (int, float)) and v > 0 else 0


def label_of(kinds, table):
    for k in kinds or []:
        base = str(k).lower()
        if base in table:
            return table[base]
        for key, lab in table.items():
            if key in base:
                return lab
    return None


class Option:
    """One thing it could do, with the parts of its score kept (they explain the choice)."""

    def __init__(self, name, p=None, offer=None, base=0.0, why=None, nxt=None, src="planner"):
        self.name, self.p, self.offer, self.src = name, p or {}, offer, src
        self.parts = {"gives": base}
        self.why = why            # (key, vars) for Nin's line why.<key>
        self.next = nxt
        self.want = None          # a LOOT: what it goes for (food, meds...): the Pulse loot model picks the room

    def add(self, part, v, why=None):
        self.parts[part] = self.parts.get(part, 0) + v
        if why is not None:
            self.why = why
        return self

    @property
    def score(self):
        return sum(self.parts.values())

    def __repr__(self):
        return "%s%s %.3f %s" % (self.name, ("#%d" % self.offer) if self.offer else "", self.score,
                                 {k: round(v, 3) for k, v in self.parts.items()})


class Mind:
    def __init__(self, mem):
        self.mem = mem
        self.db = mem.db
        self.priors = None        # Pulse priors (the Brain sets them): the loot model leans best_place
        self._schema()

    def _schema(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS places (npc TEXT NOT NULL, key TEXT NOT NULL, x REAL, y REAL, z REAL,
            kinds TEXT, seen_gt REAL, looted_gt REAL, trips INTEGER DEFAULT 0, bad_trips INTEGER DEFAULT 0,
            found INTEGER DEFAULT 0, PRIMARY KEY (npc, key));
        CREATE TABLE IF NOT EXISTS heat (npc TEXT NOT NULL, cx INTEGER NOT NULL, cy INTEGER NOT NULL, w REAL NOT NULL,
            gt REAL NOT NULL, PRIMARY KEY (npc, cx, cy));
        CREATE TABLE IF NOT EXISTS spots_seen (npc TEXT NOT NULL, x INTEGER, y INTEGER, h REAL,
            PRIMARY KEY (npc, x, y, h));
        CREATE TABLE IF NOT EXISTS evidence (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, who TEXT NOT NULL,
            gt REAL NOT NULL, kind TEXT, w REAL NOT NULL, src TEXT);
        CREATE INDEX IF NOT EXISTS evidence_pair ON evidence (npc, who);
        CREATE TABLE IF NOT EXISTS promises (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, who TEXT NOT NULL,
            mine INTEGER NOT NULL, what TEXT, made_gt REAL, due_gt REAL, state TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS goals (npc TEXT NOT NULL, kind TEXT NOT NULL, gt REAL, until_gt REAL, data TEXT,
            PRIMARY KEY (npc, kind));
        CREATE TABLE IF NOT EXISTS long_memory (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, kind TEXT NOT NULL,
            text TEXT NOT NULL, about TEXT, ref TEXT, sign TEXT, at_when TEXT, gt REAL, real REAL);
        CREATE INDEX IF NOT EXISTS long_memory_npc ON long_memory (npc, kind);
        CREATE TABLE IF NOT EXISTS place_rooms (key TEXT NOT NULL, n TEXT NOT NULL, x INTEGER, y INTEGER, z INTEGER,
            PRIMARY KEY (key, n));
        """)
        self.db.commit()

    # ------------------------------------------------------------------ learning from what Lua reports
    def on_snapshot(self, npc, rec, ctx, gt):
        for pl in ctx.get("places") or []:
            if isinstance(pl, dict) and isinstance(pl.get("key"), str):
                self.add_place(npc, pl, gt)
        for s in rec.get("dangers") or []:
            if isinstance(s, dict) and isinstance(s.get("x"), (int, float)):
                self.add_spot(npc, s, gt)
        if (ctx.get("danger") or 0) >= 0.3 and isinstance(rec.get("x"), (int, float)):
            self.add_heat(npc, rec["x"], rec["y"], 0.5 * ctx["danger"], gt, once_per_h=True)

    def add_place(self, npc, pl, gt):
        kinds = ",".join(str(k) for k in (pl.get("kinds") or []) if isinstance(k, str))
        looted = pl.get("looted")
        looted_gt = looted * 3600 if isinstance(looted, (int, float)) else None
        self.db.execute(
            "INSERT INTO places (npc, key, x, y, z, kinds, seen_gt, looted_gt) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(npc, key) DO UPDATE SET seen_gt=excluded.seen_gt, kinds=excluded.kinds, "
            "looted_gt=COALESCE(excluded.looted_gt, places.looted_gt)",
            (npc, pl["key"], pl.get("x"), pl.get("y"), pl.get("z") or 0, kinds, gt, looted_gt))
        # where each kind of room is inside it (ZNS_Bridge.roomKinds): the Pulse search order picks the first
        for r in (pl.get("rooms") or [])[:8]:
            if isinstance(r, dict) and isinstance(r.get("n"), str) and isinstance(r.get("x"), (int, float)) and                     isinstance(r.get("y"), (int, float)):
                self.db.execute("INSERT OR REPLACE INTO place_rooms (key, n, x, y, z) VALUES (?, ?, ?, ?, ?)",
                                (pl["key"], r["n"][:32], int(r["x"]), int(r["y"]), int(r.get("z") or 0)))
        self.db.commit()

    def rooms_near(self, npc, x, y, r=12):
        """The rooms of the known building nearest (x, y) within r tiles: [{n, x, y, z}] (empty = none known)."""
        row = self.db.execute("SELECT key FROM places WHERE npc=? AND abs(x-?)<=? AND abs(y-?)<=? "
                              "ORDER BY ((x-?)*(x-?)+(y-?)*(y-?)) LIMIT 1", (npc, x, r, y, r, x, x, y, y)).fetchone()
        if row is None:
            return []
        return [{"n": n, "x": rx, "y": ry, "z": rz} for n, rx, ry, rz in self.db.execute(
            "SELECT n, x, y, z FROM place_rooms WHERE key=?", (row[0],))]

    def add_spot(self, npc, s, gt):
        cur = self.db.execute("INSERT OR IGNORE INTO spots_seen (npc, x, y, h) VALUES (?, ?, ?, ?)",
                              (npc, int(s["x"]), int(s["y"]), float(s.get("h") or 0)))
        if cur.rowcount:
            self.add_heat(npc, s["x"], s["y"], HEAT_SPOT, gt)

    def heat_at(self, npc, x, y, gt):
        row = self.db.execute("SELECT w, gt FROM heat WHERE npc=? AND cx=? AND cy=?",
                              (npc, int(x // CELL), int(y // CELL))).fetchone()
        if row is None:
            return 0.0
        return row[0] * 0.5 ** (max(0.0, gt - row[1]) / 3600 / HEAT_HALF_H)

    def add_heat(self, npc, x, y, w, gt, once_per_h=False):
        cx, cy = int(x // CELL), int(y // CELL)
        row = self.db.execute("SELECT w, gt FROM heat WHERE npc=? AND cx=? AND cy=?", (npc, cx, cy)).fetchone()
        if row is not None and once_per_h and gt - row[1] < 3600:
            return
        now_w = (row[0] * 0.5 ** (max(0.0, gt - row[1]) / 3600 / HEAT_HALF_H) if row else 0) + w
        self.db.execute("INSERT INTO heat (npc, cx, cy, w, gt) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(npc, cx, cy) DO UPDATE SET w=excluded.w, gt=excluded.gt",
                        (npc, cx, cy, now_w, gt))
        self.db.commit()

    def route_heat(self, npc, ax, ay, bx, by, gt):
        """The worst zombie heat on the straight way there (sampled every CELL tiles, both ends included)."""
        dist = math.sqrt(d2(ax, ay, bx, by))
        steps = max(1, int(dist // CELL))
        worst = 0.0
        for i in range(steps + 1):
            f = i / steps
            worst = max(worst, self.heat_at(npc, ax + (bx - ax) * f, ay + (by - ay) * f, gt))
        return worst

    def on_event(self, npc, msg, rec):
        kind, who, text, gt = msg.get("kind"), msg.get("who"), msg.get("text") or "", msg["gt"]
        pos = (rec or {}).get("x"), (rec or {}).get("y")
        if kind in ("hurt", "bitten", "downed") and who == "zombie" and isinstance(pos[0], (int, float)):
            self.add_heat(npc, pos[0], pos[1], HEAT_HURT, gt)
            home = (rec or {}).get("home")
            if home and d2(pos[0], pos[1], home.get("x", 0), home.get("y", 0)) < 15 * 15:
                self.set_goal(npc, "breakin", gt, gt + 7 * 24 * 3600, str(self.breakins(npc, gt) + 1))
        if kind == "request" and who and text.startswith("accepted:"):
            # they said yes to bringing it something: their promise
            self.promise(npc, who, False, text.split(":", 1)[1][:32], gt, gt + 24 * 3600)
        if kind == "gift" and who:
            self.db.execute("UPDATE promises SET state='kept' WHERE npc=? AND who=? AND mine=0 AND state='open'",
                            (npc, who))
            self.db.commit()
        if kind == "checkin" and who and "|" in text:
            # their check-in answer (ZNS_Talk): "checkin.sleep:sleep_bad|when I asked ..., they said ...". A note,
            # so the free talk knows it and "you came back" can bring it up (brain.on_event)
            self.mem.add_note(npc, who, gt, text.split("|", 1)[1][:200], imp=CHECKIN_NOTE_IMP)
        if kind == "news":
            self.on_news(npc, text, gt)
        if kind == "hunted" and ":" in text:
            # ZNS_BodyActsHunt: "<animalType>:<x>,<y>,<z>": the carcass is there, butcher it next
            spot = text.split(":", 1)[1]
            if all(part.strip().lstrip("-").replace(".", "", 1).isdigit() for part in spot.split(",")[:2]):
                self.set_goal(npc, "butcher_at", gt, gt + 6 * 3600, spot[:40])

    NEWS_HEAT = {"horde": 1.0, "raiders": 0.8, "camp": 0.6, "battle": 0.6, "deathZ": 0.5}

    def on_news(self, npc, text, gt):
        """F4 "around here" news it learned (seen or told): a horde, raiders, a camp, a fight, someone killed by
        zombies there = heat on its map, as sure as the news (c) and bigger with more of them (n). "cleared" (a player
        cleared it) cools that square."""
        f = dict(part.split("=", 1) for part in str(text).split() if "=" in part)
        try:
            x, y = float(f.get("x")), float(f.get("y"))
        except (TypeError, ValueError):
            return
        try:
            c = max(0.0, min(1.0, float(f.get("c", 1))))
        except ValueError:
            c = 1.0
        k = f.get("k")
        if k in self.NEWS_HEAT:
            n = f.get("n")
            more = min(2.0, 1 + (int(n) / 20 if n and n.isdigit() else 0))
            self.add_heat(npc, x, y, HEAT_HOT * self.NEWS_HEAT[k] * c * more, gt)
        elif k == "cleared":
            self.cool(npc, x, y, gt, c)

    def cool(self, npc, x, y, gt, share=1.0):
        cx, cy = int(x // CELL), int(y // CELL)
        row = self.db.execute("SELECT w, gt FROM heat WHERE npc=? AND cx=? AND cy=?", (npc, cx, cy)).fetchone()
        if row is not None:
            now_w = row[0] * 0.5 ** (max(0.0, gt - row[1]) / 3600 / HEAT_HALF_H) * (1 - share)
            self.db.execute("UPDATE heat SET w=?, gt=? WHERE npc=? AND cx=? AND cy=?", (now_w, gt, npc, cx, cy))
            self.db.commit()

    def on_rel(self, npc, who, field, delta, why, gt):
        """What relations.py made of an event is the evidence of an opinion (trust and liking moves)."""
        if field in ("trust", "liking") and delta:
            self.add_evidence(npc, who, delta if field == "trust" else delta / 2, why or field, gt, "seen")

    def forget_person(self, who, gt):
        """A player's character died (ZNS_Legacy): for every NPC the next one on that account is a stranger. What
        they held about the old one is kept under an archive name (who~<game hour>): the past stays (the diary, its
        grief), nothing of it counts for the new character. Their open promises to and from it are void."""
        old = base = "%s~%d" % (who, int(gt // 3600))
        n = 1
        # an archive name nobody has yet: a second lifeEnded in the same game hour (two quick deaths, or Lua saying it
        # twice) renamed into the first one's rows and the people table's (npc, who) key stopped it half way, and
        # the half that ran was committed later (sweep 11-20 engine #6; engine audit 11-27)
        while self.db.execute("SELECT 1 FROM people WHERE who=? UNION ALL SELECT 1 FROM evidence WHERE who=? "
                              "LIMIT 1", (old, old)).fetchone() is not None:
            n += 1
            old = "%s-%d" % (base, n)
        self.db.execute("UPDATE evidence SET who=? WHERE who=?", (old, who))
        self.db.execute("UPDATE promises SET state='void' WHERE who=? AND state='open'", (who,))
        self.db.execute("UPDATE promises SET who=? WHERE who=?", (old, who))
        for table in ("notes", "chat", "events"):
            self.db.execute("UPDATE %s SET who=? WHERE who=?" % table, (old, who))
        self.db.execute("UPDATE people SET who=? WHERE who=?", (old, who))
        try:
            self.db.execute("UPDATE heard_fts SET who=? WHERE who=?", (old, who))
        except Exception:           # the language layer's table may not exist (a brain without it)
            pass
        self.db.execute("DELETE FROM goals WHERE data=?", (who,))
        self.db.execute("UPDATE long_memory SET ref=? WHERE ref=? AND about='person'", (old, who))
        self.db.commit()
        return old

    def kept_promise(self, npc, who, gt):
        self.db.execute("UPDATE promises SET state='kept' WHERE npc=? AND who=? AND mine=1 AND state='open'",
                        (npc, who))
        self.db.commit()

    def on_result(self, npc, msg, p, gt):
        """How a trip it chose went (p = the params we sent): a LOOT done empties that place for a while, a failed
        one counts as a bad trip (it learns its own odds)."""
        it_name = msg.get("name")
        status = msg.get("status")
        if it_name in ("VISIT", "GIVE") and status == "done" and (p or {}).get("reason") == "promise":
            self.kept_promise(npc, p.get("who"), gt)
            return
        if it_name in ("HUNT", "BUTCHER", "LEARN", "GIVE") and status in ("failed", "rejected") and                 not (status == "rejected" and protocol.late_reject(msg.get("why"))):
            # "no knife", "no weapon", "doesn't have it", "unknown skill": not again for a while
            self.set_goal(npc, "cant:" + it_name, gt, gt + CANT_H * 3600, str(msg.get("why") or "")[:64])
            if it_name == "BUTCHER":
                self.drop_goal(npc, "butcher_at")
            return
        if it_name == "BUTCHER" and status == "done":
            self.drop_goal(npc, "butcher_at")
            return
        if it_name == "LEARN" and status == "done":
            self.set_goal(npc, "learned", gt, gt + LEARN_GAP_H * 3600, str((p or {}).get("name") or ""))
            return
        if it_name != "LOOT" or msg.get("status") not in ("done", "failed"):
            return
        x, y = (p or {}).get("x"), (p or {}).get("y")
        if not isinstance(x, (int, float)):
            return
        row = self.db.execute("SELECT key FROM places WHERE npc=? ORDER BY ((x-?)*(x-?)+(y-?)*(y-?)) LIMIT 1",
                              (npc, x, x, y, y)).fetchone()
        if row is None:
            return
        ok = msg["status"] == "done"
        # done: emptied, not again for LOOT_AGAIN_H. Failed: it couldn't get in or was cut off; before 11-27 only a
        # bad trip was counted and the same building kept winning (the 11-27 sim: 21 of 25 runs to emptied or failed
        # places). It is skipped LOOT_FAILED_H, as if emptied that long ago
        mark = gt if ok else gt - (LOOT_AGAIN_H - LOOT_FAILED_H) * 3600
        self.db.execute("UPDATE places SET trips=trips+1, bad_trips=bad_trips+?, looted_gt=CASE WHEN looted_gt IS "
                        "NULL OR looted_gt < ? THEN ? ELSE looted_gt END WHERE npc=? AND key=?",
                        (0 if ok else 1, mark, mark, npc, row[0]))
        self.db.commit()

    def forget(self, gt):
        """Let what has faded go (once a game hour, with MemoryStore.forget). Returns how many rows went."""
        gone = 0
        cur = self.db.execute("DELETE FROM spots_seen WHERE h < ?", (gt / 3600.0 - SPOT_KEEP_H,))
        gone += cur.rowcount
        drop = [(n, cx, cy) for n, cx, cy, w, t in self.db.execute("SELECT npc, cx, cy, w, gt FROM heat")
                if abs(w) * 0.5 ** (max(0.0, gt - t) / 3600 / HEAT_HALF_H) < HEAT_FORGET]
        self.db.executemany("DELETE FROM heat WHERE npc=? AND cx=? AND cy=?", drop)
        gone += len(drop)
        drop = [(i,) for i, w, t in self.db.execute("SELECT id, w, gt FROM evidence WHERE src != 'lesson'")
                if abs(w) * 0.5 ** (max(0.0, gt - t) / 3600 / TRUST_HALF_H) < EVIDENCE_FORGET]
        self.db.executemany("DELETE FROM evidence WHERE id=?", drop)
        gone += len(drop)
        old = gt - CLOSED_KEEP_H * 3600
        gone += self.db.execute("DELETE FROM promises WHERE state != 'open' AND COALESCE(due_gt, made_gt, 0) < ?",
                                (old,)).rowcount
        gone += self.db.execute("DELETE FROM goals WHERE until_gt IS NOT NULL AND until_gt < ?",
                                (gt - 24 * 3600,)).rowcount
        try:
            gone += self.db.execute("DELETE FROM facts WHERE gt < ?", (old,)).rowcount
        except Exception:            # a brain built on a bare database (no memory tables)
            pass
        self.db.commit()
        return gone

    # ------------------------------------------------------------------ opinions
    def add_evidence(self, npc, who, w, kind, gt, src="seen"):
        self.db.execute("INSERT INTO evidence (npc, who, gt, kind, w, src) VALUES (?, ?, ?, ?, ?, ?)",
                        (npc, who, gt, str(kind)[:32], float(w), src))
        self.db.commit()

    def opinion(self, npc, who, gt, rec=None):
        """(trust -1..1, how sure 0..1, the strongest reason kind). From what it saw (fading over days) and Lua's own
        trust number for that person."""
        rows = self.db.execute("SELECT w, gt, kind FROM evidence WHERE npc=? AND who=?", (npc, who)).fetchall()
        total, strongest, sw = 0.0, None, 0.0
        for w, t, kind in rows:
            v = w * 0.5 ** (max(0.0, gt - t) / 3600 / TRUST_HALF_H)
            total += v
            if abs(v) > sw:
                sw, strongest = abs(v), kind
        lua = (((rec or {}).get("rel") or {}).get(who) or {}).get("trust")
        seen = math.tanh(total / 30)
        trust = seen if lua is None else 0.5 * seen + 0.5 * max(-1, min(1, lua / 100))
        sure = 1 - 0.7 ** len(rows)
        # what Lua's reputation knows of this person (ZNS_Opinion, rec.op): a kill it saw or believes caps trust for
        # good ("a killer is always a killer"), anger lowers it while it lasts
        for o in (rec or {}).get("op") or []:
            if isinstance(o, dict) and o.get("who") == who:
                if (o.get("km") or 0) > 0:
                    if isinstance(o.get("cap"), (int, float)):
                        trust = min(trust, o["cap"] / 100)
                    strongest = "killed someone"
                    sure = max(sure, 0.6)
                trust -= (o.get("ang") or 0) / 200
                break
        return max(-1.0, min(1.0, trust)), sure, strongest

    # ------------------------------------------------------------------ promises and goals
    def promise(self, npc, who, mine, what, gt, due_gt):
        self.db.execute("INSERT INTO promises (npc, who, mine, what, made_gt, due_gt) VALUES (?, ?, ?, ?, ?, ?)",
                        (npc, who, 1 if mine else 0, what, gt, due_gt))
        self.db.commit()

    def promises(self, npc, mine=None, state="open"):
        q = "SELECT id, who, mine, what, made_gt, due_gt, state FROM promises WHERE npc=? AND state=?"
        args = [npc, state]
        if mine is not None:
            q += " AND mine=?"
            args.append(1 if mine else 0)
        return [dict(zip(("id", "who", "mine", "what", "made_gt", "due_gt", "state"), r))
                for r in self.db.execute(q + " ORDER BY due_gt", args).fetchall()]

    def settle_promises(self, npc, gt):
        """Theirs past due without the thing: broken (it remembers, and trusts them less). Ours past due: dropped."""
        for p in self.promises(npc):
            if p["due_gt"] is not None and gt > p["due_gt"]:
                self.db.execute("UPDATE promises SET state='broken' WHERE id=?", (p["id"],))
                if not p["mine"]:
                    self.add_evidence(npc, p["who"], -6, "broke a promise", gt, "seen")
        self.db.commit()

    def set_goal(self, npc, kind, gt, until_gt, data=None):
        self.db.execute("INSERT INTO goals (npc, kind, gt, until_gt, data) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(npc, kind) DO UPDATE SET gt=excluded.gt, until_gt=excluded.until_gt, "
                        "data=excluded.data", (npc, kind, gt, until_gt, data))
        self.db.commit()

    def goal(self, npc, kind, gt):
        row = self.db.execute("SELECT gt, until_gt, data FROM goals WHERE npc=? AND kind=?", (npc, kind)).fetchone()
        if row is None or (row[1] is not None and gt > row[1]):
            return None
        return {"gt": row[0], "until": row[1], "data": row[2]}

    def drop_goal(self, npc, kind):
        self.db.execute("DELETE FROM goals WHERE npc=? AND kind=?", (npc, kind))
        self.db.commit()

    def breakins(self, npc, gt):
        g = self.goal(npc, "breakin", gt)
        return int(g["data"]) if g and g["data"] and g["data"].isdigit() else 0

    # ------------------------------------------------------------------ places
    def best_place(self, npc, rec, gt, want="food", night_now=False):
        """The best known place for what it wants: the right kind of rooms, not emptied lately, a calm way there,
        not too far, trips there that went well. (score, row, label) or None."""
        table = FOOD_KINDS if want == "food" else MEDS_KINDS
        ax, ay = rec.get("x") or 0, rec.get("y") or 0
        best = None
        for key, x, y, z, kinds, looted_gt, trips, bad in self.db.execute(
                "SELECT key, x, y, z, kinds, looted_gt, trips, bad_trips FROM places WHERE npc=?", (npc,)):
            if key == rec.get("homeKey"):
                continue
            lab = label_of((kinds or "").split(","), table)
            if lab is None:
                continue
            if looted_gt is not None and gt - looted_gt < LOOT_AGAIN_H * 3600:
                continue
            if any(d2(x, y, ax_, ay_) <= self.AVOID_R2 for ax_, ay_ in getattr(self, "_avoid", ())):
                continue                         # where it lost someone (F6): not this one
            lesson = self.place_lesson(npc, key, night_now)
            if lesson == "bad":
                continue                         # what it learned there (the long-term memory): not this one
            dist = math.sqrt(d2(ax, ay, x, y))
            heat = self.route_heat(npc, ax, ay, x, y, gt)
            s = 1.0 - dist / 300 - heat * (0.5 if night_now else 0.3) - 0.2 * bad / max(1, trips)
            if lesson == "good":
                s += 0.15
            if lab in ("grocery", "pharmacy", "store"):
                s += 0.15
            # real players (Pulse loot model): rooms where they take this more often than usual count a little more
            pri = self.priors
            if pri is not None and pri.on:
                s += pri.place_loot(want, [k for k in (kinds or "").split(",") if k])
            if best is None or s > best[0]:
                best = (s, {"key": key, "x": x, "y": y, "z": z or 0, "heat": heat, "dist": dist}, lab)
        return best

    # ------------------------------------------------------------------ long-term memory (ai.py's daily review)
    # What the NPC made of its days: lasting memories, lessons and beliefs ("the east side is dangerous at night",
    # "Nin keeps promises"), its life story and goal. Written once a real day by Sonnet's consolidation (ai.Diary),
    # kept across restarts; read here in its choices (places it learned to avoid or trust) and by its opinions
    # (lessons about people are evidence). Without a key nothing is written and nothing changes.
    def long_term(self, npc, kind=None, limit=20):
        q = "SELECT kind, text, about, ref, sign, at_when, gt FROM long_memory WHERE npc=?"
        args = [npc]
        if kind is not None:
            q += " AND kind=?"
            args.append(kind)
        rows = self.db.execute(q + " ORDER BY gt DESC, id DESC LIMIT ?", args + [limit]).fetchall()
        return [dict(zip(("kind", "text", "about", "ref", "sign", "when", "gt"), r)) for r in rows]

    def place_lesson(self, npc, key, night_now):
        """'bad' / 'good' when it learned something about this place (for now: day, night or any time), else None."""
        for sign, when in self.db.execute("SELECT sign, at_when FROM long_memory WHERE npc=? AND kind='lesson' AND "
                                          "about='place' AND ref=?", (npc, key)):
            if when in (None, "any") or (when == "night") == bool(night_now):
                return sign
        return None

    LESSON_W = 5.0          # a lesson about a person: one piece of evidence, replaced each review (a seen deed: 10+)

    def set_lessons(self, npc, lessons, gt, real):
        """The review's full list of lessons replaces the old one; lessons about people become evidence."""
        self.db.execute("DELETE FROM long_memory WHERE npc=? AND kind='lesson'", (npc,))
        self.db.execute("DELETE FROM evidence WHERE npc=? AND src='lesson'", (npc,))
        for l in lessons:
            self.db.execute("INSERT INTO long_memory (npc, kind, text, about, ref, sign, at_when, gt, real) "
                            "VALUES (?, 'lesson', ?, ?, ?, ?, ?, ?, ?)",
                            (npc, l["text"], l["about"], l.get("ref") or "", l["sign"], l.get("when") or "any", gt, real))
            if l["about"] == "person" and l.get("ref"):
                w = self.LESSON_W if l["sign"] == "good" else -self.LESSON_W
                self.add_evidence(npc, l["ref"], w, "learned: " + l["text"][:20], gt, src="lesson")
        self.db.commit()

    def set_long(self, npc, kind, text, gt, real):
        """Its life story or goal now (one each, replaced)."""
        self.db.execute("DELETE FROM long_memory WHERE npc=? AND kind=?", (npc, kind))
        self.db.execute("INSERT INTO long_memory (npc, kind, text, gt, real) VALUES (?, ?, ?, ?, ?)",
                        (npc, kind, text, gt, real))
        self.db.commit()

    LASTING_MAX = 24

    def add_lasting(self, npc, text, gt, real):
        """A moment that mattered, kept for good (the oldest go past LASTING_MAX)."""
        self.db.execute("INSERT INTO long_memory (npc, kind, text, gt, real) VALUES (?, 'memory', ?, ?, ?)",
                        (npc, text, gt, real))
        self.db.execute("DELETE FROM long_memory WHERE npc=? AND kind='memory' AND id NOT IN (SELECT id FROM "
                        "long_memory WHERE npc=? AND kind='memory' ORDER BY gt DESC, id DESC LIMIT ?)",
                        (npc, npc, self.LASTING_MAX))
        self.db.commit()

    # ------------------------------------------------------------------ choosing
    def choose(self, npc, rec, ctx, gt, snaps=None, rand=None):
        """The best option and all of them (best first). Every option keeps its score parts; the winner's main
        reason is its `why`."""
        self.settle_promises(npc, gt)
        self._avoid = self.avoid_spots(rec, ctx)
        hour = ctx.get("hour")
        is_night = night(hour)
        danger = ctx.get("danger") or 0
        opts = []
        # the planner's actions: needs, routine, weather, wants (planner.py)
        for name in planner.ACTION_NAMES:
            s = planner.score(rec, ctx, name)
            if s is None:
                continue
            iname, params = planner.ACTIONS[name]["intent"](rec, ctx)
            opts.append(Option(iname, params, base=s, src="planner:" + name))
        self._food(npc, rec, ctx, gt, opts, is_night, hour)
        self._winter(npc, rec, ctx, gt, opts)
        self._promises(npc, rec, gt, opts)
        self._friends(npc, rec, ctx, gt, opts, snaps or {})
        self._social(npc, rec, ctx, gt, opts, snaps or {})
        self._home(npc, rec, ctx, gt, opts)
        self._farming(rec, ctx, opts)
        self._hunt(npc, rec, ctx, gt, opts, is_night)
        self._learn(npc, rec, ctx, gt, opts, snaps or {})
        self._offers(npc, rec, ctx, gt, opts)
        self._diary(npc, gt, opts)
        self._memory_places(rec, ctx, opts)
        self._sources(npc, rec, ctx, gt, opts, snaps or {})
        self._variety(rec, ctx, opts)
        if danger >= 0.5:
            for o in opts:
                if o.name not in ("HIDE", "GO_HOME"):
                    o.add("risk", -0.3 * danger)
        sup = rec.get("supplies") or {}
        if (sup.get("food") or 0) >= STOCKED and (sup.get("water") or 0) >= STOCKED:
            for o in opts:
                if o.src == "planner:LOOT" and o.parts.get("gives", 0) > 0:
                    o.add("stocked", -(1 - STOCKED_KEEP) * o.parts["gives"])
        # nothing to fill: the planner's EAT / DRINK / COOK / WASH with that need already full get no more than IDLE
        # (WASH at 99.6 % hygiene won on its tidiness bonus alone, every 10 game minutes off-screen: 11-24 zns_out)
        for o in opts:
            k = SATED.get(o.src)
            v = (rec.get("needs") or {}).get(k) if k is not None else None
            if isinstance(v, (int, float)) and v >= SATED_AT and o.score > planner.IDLE_BASE:
                o.add("full", planner.IDLE_BASE - 0.01 - o.score)
        if not opts:
            return None, []
        opts.sort(key=lambda o: -o.score)
        best = opts[0]
        if len(opts) > 1 and best.score > 0 and opts[1].score >= best.score * (1 - CLOSE):
            best.close = True          # a close call: a model may weigh it (live mode, off by default)
        return best, opts

    def _food(self, npc, rec, ctx, gt, opts, is_night, hour):
        hunger = need(rec, "hunger")
        food = (rec.get("supplies") or {}).get("food") or 0
        if food > 0 or hunger >= 70:
            return
        if kitchen_food(rec) > 0:
            # nothing on it, but its own kitchen has food: cook at home (going home first), no run needed
            gap = (100 - hunger) / 100
            if ctx.get("atHome"):
                opts.append(Option("COOK", {}, base=0.4 + 0.6 * gap, why=("cook_home", None), src="mind:kitchen"))
            else:
                opts.append(Option("GO_HOME", {}, base=0.35 + 0.6 * gap - (0.2 if is_night else 0),
                                   why=("cook_home", None), nxt=[{"name": "COOK", "p": {}}], src="mind:kitchen"))
            return
        gap = (100 - hunger) / 100
        best = self.best_place(npc, rec, gt, "food", is_night)
        dawn = self.goal(npc, "food_dawn", gt)
        if best is not None:
            s, pl, lab = best
            o = Option("LOOT", {"x": pl["x"], "y": pl["y"], "z": pl["z"]}, base=0.25 + 0.6 * gap * max(0.2, s),
                       why=("food_known", {"thing": lab}), src="mind:food")
            o.want = "food"
            if dawn is not None and not is_night:
                o.add("plan", 0.3, ("dawn_run", None))
            if is_night:
                hot = pl["heat"] >= HEAT_HOT * 0.5
                o.add("risk", -0.25 - (0.35 if hot else 0))
                wait_h = hours_to_dawn(hour)
                after = hunger - 4 * wait_h
                if after >= CRITICAL / 2:
                    # Nin's example: hungry at night. Waiting costs hunger but keeps it out of the dark street.
                    # The planner's own sleep / go home (if it has one) is the waiting, now with its reason.
                    why = ("wait_dawn", {"when": int(wait_h)})
                    floor = o.score + (0.2 if hot else 0.05)
                    stays = [x for x in opts if x.src in ("planner:SLEEP", "planner:GO_HOME")]
                    for x in stays:
                        x.add("plan", max(0.0, floor - x.score), why)
                    if not stays:
                        home = rec.get("home")
                        opts.append(Option("GO_HOME" if home else "WAIT", {} if home else {"seconds": 60}, base=floor,
                                           why=why, src="mind:wait"))
                    self.set_goal(npc, "food_dawn", gt, gt + (wait_h + 6) * 3600)
                else:
                    o.add("need", 0.4, ("go_now", None))
            o.next = [{"name": "EAT", "p": {}}]
            opts.append(o)
            for other in opts:
                if other.src == "planner:LOOT":
                    other.add("risk", -0.2)          # a building it just walks past: its own pick is better
        elif ctx.get("loot") is None:
            # nothing known: go and look somewhere new (an explore walk the planner doesn't do)
            pass
        else:
            for other in opts:
                if other.src == "planner:LOOT":
                    other.why = ("look_food", None)

    def _winter(self, npc, rec, ctx, gt, opts):
        w = ctx.get("weather") or {}
        cold = w.get("season") in ("autumn", "winter") or (isinstance(w.get("temp"), (int, float)) and w["temp"] < 5)
        if not cold:
            return
        food = ((rec.get("supplies") or {}).get("food") or 0) + kitchen_food(rec)   # what it carries + its kitchen
        if food / FOOD_PER_DAY >= WINTER_DAYS:
            return
        short = 1 - food / FOOD_PER_DAY / WINTER_DAYS
        for o in opts:
            if o.name == "LOOT":
                o.add("plan", 0.25 * short, ("stock_winter", None) if o.why is None or o.src.startswith("planner")
                      else None)
        if not any(o.name == "LOOT" for o in opts):
            best = self.best_place(npc, rec, gt, "food", night(ctx.get("hour")))
            if best is not None and not night(ctx.get("hour")) and (ctx.get("danger") or 0) < 0.3:
                s, pl, lab = best
                o = Option("LOOT", {"x": pl["x"], "y": pl["y"], "z": pl["z"]}, base=0.2 * short + 0.1 * s,
                           why=("stock_winter", None), src="mind:winter")
                o.want = "food"
                opts.append(o)

    DIARY_DO = {"food_run": ("LOOT",), "stock_up": ("LOOT",), "rest": ("SLEEP", "IDLE", "HOBBY"),
                "stay_home": ("GO_HOME", "SLEEP", "HOBBY", "CHORE"), "fix_home": ("CHORE",),
                "help_friend": ("TALK", "GIVE"), "visit": ("VISIT", "TALK", "WELCOME"), "explore": ("GO_TO", "LOOT")}

    def _diary(self, npc, gt, opts):
        """What it decided last night (the living diary, ai.py: goals plan:<do>) leans today: those options gain."""
        rows = self.db.execute("SELECT kind, until_gt, data FROM goals WHERE npc=? AND kind LIKE 'plan:%'",
                               (npc,)).fetchall()
        for kind, until_gt, who in rows:
            if until_gt is not None and gt > until_gt:
                continue
            names = self.DIARY_DO.get(kind[5:], ())
            for o in opts:
                if o.name in names and (not who or o.p.get("who") in (None, who)):
                    o.add("plan", 0.15, ("diary_plan", None) if o.why is None else None)

    AVOID_R2 = 15 * 15

    def avoid_spots(self, rec, ctx):
        """Places of loss or a bad fight it stays away from (F6 ctx.memPlaces), unless starving or reckless."""
        if ((rec.get("traits") or {}).get("bravery") or 50) >= 75 or need(rec, "hunger") < 25:
            return []
        return [(mp["x"], mp["y"]) for mp in ctx.get("memPlaces") or []
                if isinstance(mp, dict) and mp.get("avoid") and isinstance(mp.get("x"), (int, float))
                and isinstance(mp.get("y"), (int, float))]

    def _memory_places(self, rec, ctx, opts):
        """F6's places that remember (ctx.memPlaces): where it lost someone or had a bad fight it won't go back to
        (unless starving, or it's the reckless kind); a burial or memorial it took on comes before small things."""
        brave = ((rec.get("traits") or {}).get("bravery") or 50) >= 75
        starving = need(rec, "hunger") < 25
        for mp in ctx.get("memPlaces") or []:
            if not (isinstance(mp, dict) and mp.get("avoid") and isinstance(mp.get("x"), (int, float))):
                continue
            if brave or starving:
                continue
            for o in opts:
                x, y = getattr(o, "at", None) or (o.p.get("x"), o.p.get("y"))
                if isinstance(x, (int, float)) and isinstance(y, (int, float)) and                         d2(x, y, mp["x"], mp["y"]) <= self.AVOID_R2:
                    o.add("risk", -0.4, ("avoid_loss", {"who": str(mp.get("n") or "someone")[:64]})
                          if mp.get("k") == "loss" else ("avoid_area", None))
        for o in opts:
            if o.src == "offer:Graves" and o.name == "MOURN":
                o.add("social", 0.3)          # a burial waits for nobody

    def _farming(self, rec, ctx, opts):
        """Nin's example "farming or butchering": with the season right and food not plentiful, its garden hobby is
        worth more (food without a run). The other half, hunting and butchering: _hunt."""
        season = (ctx.get("weather") or {}).get("season")
        if season not in ("spring", "summer", "lateSummer"):
            return
        food = (rec.get("supplies") or {}).get("food") or 0
        for o in opts:
            if o.name == "HOBBY" and "garden" in str(o.p.get("name", "")).lower() and food < WINTER_DAYS * FOOD_PER_DAY:
                o.add("plan", 0.15 + (0.1 if season == "spring" else 0), ("farming", None))

    def _hunt(self, npc, rec, ctx, gt, opts, is_night):
        """Food from the land (Nin's "farming or butchering"): an animal it killed gets butchered; low on food with no
        good place to search, or stocking up in the cold, it may go hunting by day (then butcher, then cook).
        Without a weapon or a knife Lua says so, and it doesn't try again for a day."""
        spot = self.goal(npc, "butcher_at", gt)
        if spot is not None and not self.goal(npc, "cant:BUTCHER", gt):
            parts = (spot.get("data") or "").split(",")
            p = {}
            try:
                p = {"x": float(parts[0]), "y": float(parts[1]), "z": float(parts[2]) if len(parts) > 2 else 0}
            except (ValueError, IndexError):
                pass
            opts.append(Option("BUTCHER", p, base=0.8, why=("butcher", None), nxt=[{"name": "COOK", "p": {}}],
                               src="mind:butcher"))
        if is_night or (ctx.get("danger") or 0) >= 0.3 or self.goal(npc, "cant:HUNT", gt):
            return
        food = (rec.get("supplies") or {}).get("food") or 0
        hunger = need(rec, "hunger")
        season = (ctx.get("weather") or {}).get("season")
        cold = season in ("autumn", "winter")
        if food > 2 or (hunger >= 60 and not cold):
            return
        known = self.best_place(npc, rec, gt, "food", False)
        gap = (100 - hunger) / 100
        brave = ((rec.get("traits") or {}).get("bravery") or 50) / 100
        base = 0.15 + 0.35 * gap + 0.15 * brave + (0.1 if cold else 0) - (0.25 if known is not None else 0)
        skills = rec.get("skills") or {}
        base += 0.03 * min(5, skills.get("trapping") or 0) + 0.03 * min(5, skills.get("shooting") or 0)
        opts.append(Option("HUNT", {"kind": "any"}, base=base, why=("hunt", None),
                           nxt=[{"name": "BUTCHER", "p": {}}, {"name": "COOK", "p": {}}], src="mind:hunt"))

    def learn_pick(self, npc, rec, ctx, gt):
        """Which skill its life needs most now: (skill, why words). Low level and needed beats high and nice."""
        skills = rec.get("skills") or {}
        season = (ctx.get("weather") or {}).get("season")
        wants = []
        if season in ("lateSummer", "autumn", "winter"):
            wants += ["farming", "cooking"]
        if self.breakins(npc, gt) or self.db.execute(
                "SELECT COUNT(*) FROM events WHERE npc=? AND kind IN ('hurt','bitten') AND gt>=?",
                (npc, gt - 7 * 86400)).fetchone()[0] >= 2:
            wants += ["firstAid", "carpentry"]
        if self.goal(npc, "butcher_at", gt) or self.goal(npc, "cant:BUTCHER", gt):
            wants.append("butchering")
        brave = ((rec.get("traits") or {}).get("bravery") or 50)
        wants += ["shooting", "fighting"] if brave >= 65 else ["sneaking", "foraging"]
        wants += ["cooking", "carpentry", "firstAid"]
        seen, best = set(), None
        for i, sk in enumerate(wants):
            if sk in seen:
                continue
            seen.add(sk)
            lvl = skills.get(sk) or 0
            score = (10 - lvl) - i * 0.5
            if best is None or score > best[0]:
                best = (score, sk)
        return best[1]

    def _learn(self, npc, rec, ctx, gt, opts, snaps):
        """At most one learning session a day, when nothing presses: the skill its life needs, from a friend who knows
        it two levels better (a lesson) if there is one around, else a book or practice (Lua picks)."""
        if self.goal(npc, "learned", gt) or self.goal(npc, "cant:LEARN", gt):
            return
        if night(ctx.get("hour")) or (ctx.get("danger") or 0) >= 0.2:
            return
        if min(need(rec, "hunger"), need(rec, "thirst"), need(rec, "energy")) < 45:
            return
        sk = self.learn_pick(npc, rec, ctx, gt)
        mine = (rec.get("skills") or {}).get(sk) or 0
        p = {"name": sk}
        for other, (orec, _c, _g) in snaps.items():
            rel = (rec.get("rel") or {}).get(other) or {}
            if other != npc and (rel.get("liking") or 0) >= FRIEND_LIKING and \
                    ((orec.get("skills") or {}).get(sk) or 0) >= mine + 2:
                p.update(kind="lesson", who=other)
                break
        fun_gap = (100 - need(rec, "fun")) / 100
        opts.append(Option("LEARN", p, base=0.18 + 0.1 * fun_gap, why=("learn", {"thing": SKILL_WORDS.get(sk, sk)}),
                           src="mind:learn"))

    def _promises(self, npc, rec, gt, opts):
        """Its own promises: the thing first (from stock, else a trip to a place that has it), then to that person."""
        for p in self.promises(npc, mine=True):
            left_h = ((p["due_gt"] or gt) - gt) / 3600
            urgency = 0.5 + max(0.0, 0.5 - left_h / 24)
            kind, _, word = (p["what"] or "").partition(":")
            why = ("promise", {"who": p["who"]})
            # the thing by its own word ("antibiotics"); after a "doesn't have it", by its kind ("medicine")
            item = GIVE_KIND.get(kind, word or kind) if self.goal(npc, "cant:GIVE", gt) else (word or GIVE_KIND.get(kind))
            give = {"name": "GIVE", "p": {"who": p["who"], "item": (item or "food")[:64], "reason": "promise"}}
            have = (rec.get("supplies") or {}).get(kind) or 0
            if kind in ("food", "meds") and have <= 0:
                best = self.best_place(npc, rec, gt, kind)
                if best is not None:
                    s, pl, lab = best
                    o = Option("LOOT", {"x": pl["x"], "y": pl["y"], "z": pl["z"]}, base=urgency,
                               why=why, nxt=[give], src="mind:promise")
                    o.want = kind
                    opts.append(o)
                    continue
            # it has it (or it's a thing it can't look for): hand it over, ZNS_BodyActs walks up to them
            opts.append(Option("GIVE", give["p"], base=urgency, why=why, src="mind:promise"))

    def _friends(self, npc, rec, ctx, gt, opts, snaps):
        if (ctx.get("danger") or 0) >= 0.3 or min(need(rec, "hunger"), need(rec, "energy")) < 40:
            return
        ax, ay = rec.get("x") or 0, rec.get("y") or 0
        for other, (orec, _octx, _ogt) in snaps.items():
            if other == npc or orec.get("alive") is False:
                continue
            rel = (rec.get("rel") or {}).get(other) or {}
            if (rel.get("liking") or 0) < FRIEND_LIKING:
                continue
            ox, oy = orec.get("x"), orec.get("y")
            if not isinstance(ox, (int, float)) or d2(ax, ay, ox, oy) > FRIEND_RANGE * FRIEND_RANGE:
                continue
            hungry = need(orec, "hunger") < 25
            trouble = hungry or need(orec, "safety") < 25 or (orec.get("moodScore") or 0) < -40
            if not trouble:
                continue
            name = orec.get("name") or other
            food = (rec.get("supplies") or {}).get("food") or 0
            if hungry and food >= 2 and not self.goal(npc, "cant:GIVE", gt):
                # a hungry friend and food to spare: bring them some (ZNS_BodyActs GIVE to an NPC)
                opts.append(Option("GIVE", {"who": other, "item": "food", "count": 1, "reason": "friend"},
                                   base=0.45 + rel.get("liking", 0) / 400, why=("give_friend", {"who": name}),
                                   src="mind:friend"))
            else:
                opts.append(Option("TALK", {"who": other, "topic": "help"}, base=0.35 + rel.get("liking", 0) / 400,
                                   why=("help_friend", {"who": name}), src="mind:friend"))

    # lane L5 (12-12): who a lonely NPC walks over to: a neighbour nearby beats a friend across town (planner
    # social_score = ZNS_Planner P.socialScore, the rule ZNS_Social.want uses). Only with planVariety on (ctx.variety):
    # an older mod offers its own pick through ZNS_Social.want.
    SOCIAL_LONELY = 60          # social need under this: lonely
    SOCIAL_BASE = 0.1
    SOCIAL_NEED = 0.4           # + this x how lonely

    def _social(self, npc, rec, ctx, gt, opts, snaps):
        if ctx.get("variety") is None or ctx.get("far") or (ctx.get("danger") or 0) >= 0.2 or night(ctx.get("hour")):
            return
        social = need(rec, "social")
        lonely = social < self.SOCIAL_LONELY
        partner = (rec.get("soc") or {}).get("partner")
        ax, ay = rec.get("x") or 0, rec.get("y") or 0
        best = None
        rels = rec.get("rel") or {}
        for other in sorted(rels):                  # only people it has a tie with (cheaper than every snapshot)
            if other == npc or other not in snaps:
                continue
            orec, octx, _ogt = snaps[other]
            if orec.get("alive") is False or (octx or {}).get("far") or orec.get("kind") not in (None, "survivor"):
                continue
            ox, oy = orec.get("x"), orec.get("y")
            if not isinstance(ox, (int, float)) or not isinstance(oy, (int, float)):
                continue
            rel = rels.get(other)
            sc = planner.social_score(rel, math.sqrt(d2(ax, ay, ox, oy)), other == partner, lonely)
            if sc is not None and (best is None or sc > best[0]):
                best = (sc, other, orec)
        if best is None:
            return
        sc, other, orec = best
        lone = max(0.0, (self.SOCIAL_LONELY - social) / self.SOCIAL_LONELY)
        opts.append(Option("TALK", {"who": other, "topic": "partner" if other == partner else "visit"},
                           base=self.SOCIAL_BASE + self.SOCIAL_NEED * lone + sc, src="mind:social"))

    # lane L5 (12-12): the planner's variety rule on every option that isn't the planner's own (those have it in
    # planner.score): the same hobby, person or gathering too soon is dropped, a recent kind of act scores less. Only
    # acts in planner.VARIETY; survival never. Offers keep the person they are about.
    def _sources(self, npc, rec, ctx, gt, opts, snaps):
        """Options from registered sources (SOURCES), as Options with their score kept in parts["gives"]."""
        for sid, fn in list(SOURCES):
            try:
                got = fn(self, npc, rec, ctx, gt, snaps) or []
            except Exception:  # noqa: BLE001 - one bad source never stops a decision
                log.exception("option source %s failed for %s", sid, npc)
                continue
            for d in got:
                if not isinstance(d, dict) or not isinstance(d.get("name"), str) or \
                        not isinstance(d.get("score"), (int, float)) or isinstance(d.get("score"), bool):
                    continue
                p = dict(d.get("p") or {})
                if d.get("who") is not None:
                    p.setdefault("who", d["who"])
                o = Option(d["name"], p, base=float(d["score"]), why=d.get("why"), src=str(d.get("src") or "source:" + sid))
                o.exempt = bool(d.get("exempt"))
                if isinstance(d.get("x"), (int, float)) and isinstance(d.get("y"), (int, float)):
                    o.at = (d["x"], d["y"])
                opts.append(o)

    VARIETY_EXEMPT_WHY = ("scared", "hungry", "medicine")

    def _variety(self, rec, ctx, opts):
        if ctx.get("variety") is None:
            return
        keep = []
        for o in opts:
            if o.src.startswith("planner:") or getattr(o, "exempt", False):
                keep.append(o)
                continue
            v = planner.variety(rec, ctx, o.name, getattr(o, "vp", None) or o.p)
            if v is None:
                continue
            if v:
                o.add("variety", v)
            keep.append(o)
        opts[:] = keep

    def _home(self, npc, rec, ctx, gt, opts):
        n = self.breakins(npc, gt)
        if self.goal(npc, "big:move_out", gt) is not None:
            n = max(n, BREAKINS_MOVE)            # the weekly review says it's time to go (ai.py)
        if n < BREAKINS_MOVE or rec.get("home") is None:
            return
        fh = ctx.get("freeHouse")
        if fh and d2(fh["x"], fh["y"], rec["home"]["x"], rec["home"]["y"]) >= 30 * 30:
            opts.append(Option("CLAIM_HOME", {"x": fh["x"], "y": fh["y"], "z": fh.get("z") or 0}, base=0.6 + 0.1 * n,
                               why=("move_out", {"when": n}), src="mind:home"))

    # advisers whose ideas are nearly always right when they come: D8 offers a breakdown only when it's safe and due
    # (waiting keeps the NPC at the brink), and comforting a friend who's falling apart beats small things
    ADVISER_WEIGHT = {("BreakdownsServer", "BREAKDOWN"): 0.6, ("BreakdownsServer", "CONSOLE"): 0.45,
                      ("HolidaysServer", "HOLIDAY"): 0.3,       # a friend's birthday, a holiday: once a year
                      ("Roles", "WORK"): 0.2,                    # its role around here (medic, cook, lookout...)
                      # bodies and the house (ZNS_Corpses, ZNS_LifeDetails): a downed friend first, then a body
                      # that will get up, the chores after; searching a body counts more when it's out of supplies
                      ("Corpses", "RESCUE"): 0.6, ("BodyActs", "RESCUE"): 0.6, ("BodyActs", "PUT_DOWN"): 0.4,
                      ("BodyActs", "SEARCH_BODY"): 0.05, ("BodyActs", "CLEAR_BODIES"): 0.15,
                      ("BodyActs", "GENERATOR"): 0.1}
    SEARCH_NEEDY = 0.25      # SEARCH_BODY with no food or no water left
    # whole advisers, whatever they offer: another mod's goal for this NPC (G1 mod API) should usually happen
    ADVISER_FROM = {"API": 0.35}

    def _offers(self, npc, rec, ctx, gt, opts):
        social = (100 - need(rec, "social")) / 100
        for o in ctx.get("offers") or []:
            if not isinstance(o, dict) or not isinstance(o.get("k"), int):
                continue
            base = 0.3 + 0.25 * social + (0.4 if o.get("resume") else 0)
            opt = Option(o.get("name") or "IDLE", None, offer=o["k"], base=base, src="offer:" + str(o.get("from")))
            if (ctx.get("danger") or 0) < 0.3:
                opt.add("adviser", self.ADVISER_WEIGHT.get((o.get("from"), o.get("name")), 0.0)
                        + self.ADVISER_FROM.get(o.get("from"), 0.0))
            elif o.get("name") == "BREAKDOWN":
                opt.add("risk", -1.0)                   # it was offered when safe; it isn't now
            elif o.get("name") == "RESCUE":
                # offered even in danger (a downed friend can't wait): its weight stands; Lua's reflexes still win
                opt.add("adviser", self.ADVISER_WEIGHT.get((o.get("from"), "RESCUE"), 0.6))
            if o.get("name") == "SEARCH_BODY":
                sup = rec.get("supplies") or {}
                if (sup.get("food") or 0) <= 0 or (sup.get("water") or 0) <= 0:
                    opt.add("need", self.SEARCH_NEEDY)
            who = o.get("who")
            # lane L5: an idea picked up again (zombies cut it short) or a visit for an urgent need is never held back
            # (= ZNS_Variety.exempt; VARIETY_EXEMPT_WHY = ZNS_VisitData URGENT reasons)
            opt.exempt = bool(o.get("resume")) or o.get("why") in self.VARIETY_EXEMPT_WHY
            if who:
                opt.vp = {"who": who}                  # lane L5: the person it is about, for the variety keys
                trust, sure, _ = self.opinion(npc, who, gt, rec)
                opt.add("social", 0.3 * trust * max(0.3, sure))
            if isinstance(o.get("x"), (int, float)) and isinstance(o.get("y"), (int, float)):
                opt.at = (o["x"], o["y"])                 # where the idea takes it (the offer's own spot)
            if isinstance(o.get("x"), (int, float)):
                h = self.route_heat(npc, rec.get("x") or 0, rec.get("y") or 0, o["x"], o["y"], gt)
                if h >= HEAT_HOT:
                    opt.add("risk", -0.3, ("avoid_area", None))
            opts.append(opt)
