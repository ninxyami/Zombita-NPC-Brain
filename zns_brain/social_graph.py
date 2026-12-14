"""NPC to NPC social graph with history (Living World S1, 12-12; docs/LIVING_WORLD_V2_2026-12-09.md Part 2B.6 piece 1).

Three tables in the Brain's SQLite file (the memory store's file, beside `people`, which is shaped for players):

- `acq(a, b)`: how a sees b. One row per known pair per direction: first_gt, last_gt, meets, hours_together,
  affinity (fixed per pair from birth traits, appraisal.affinity), familiarity, liking, trust, respect, fear,
  attraction, status, kin (a family tie from the cast, e.g. "sisters"), tie (the cast's "people they knew before"
  kind), knows_home (+ where), last_reason, status_gt (since when), clashes, asked_gt (last time a asked b out),
  bigs (big shared events: a rescue, a horde survived together), helps (help when it mattered), wrongs (grave wrongs:
  a theft, a beating, a death blamed), last_place (the last place key they met at: a lonely NPC goes back there).
- `shared(a, b, gt, kind, weight, place)`: what the two went through together. The doer first (a saved b, a stole
  from b); a symmetric one (fought together, sheltered together) stores the pair in id order.
- `social_story(gt, a, b, kind, text)`: one plain line per status change and per big moment: the town sim's
  stories.txt, later the staff command /npcstories and diary material (Part 2B.6 piece 5).

Rows live in a dict cache while the Brain thinks and are written in one batch by flush() (once a game hour, or at the
end of a Brain turn). Lua stays the owner of the top relations it needs to act (rec.rel); the Brain owns the full
graph. Sending changes to Lua (`rel` messages, the 10 -> 16 mirror) is S2/S3, not built here.

Nothing here uses chance. Ties are broken by tiebreak(): a hash of the pair and the hour, so a seed replays.
"""

import sqlite3
import zlib

from . import bonds

FIELDS = ("familiarity", "liking", "trust", "respect", "fear", "attraction")
LIMITS = {"familiarity": (0, 100), "liking": (-100, 100), "trust": (-100, 100), "respect": (-100, 100),
          "fear": (0, 100), "attraction": (0, 100)}
STATUSES = ("stranger", "acquaintance", "friend", "close", "partner", "rival", "enemy")
GOOD = ("friend", "close", "partner")          # a friend or better
BAD = ("rival", "enemy")
SHARED_KEEP_DAYS = 60                          # shared rows go after the bonds have faded (2B.6 cost note)
STRANGER_KEEP_DAYS = 60                        # a stranger row not touched this long goes

COLS = ("a", "b", "first_gt", "last_gt", "meets", "hours_together", "affinity") + FIELDS + (
    "status", "status_gt", "kin", "tie", "knows_home", "home_x", "home_y", "last_reason", "clashes", "asked_gt",
    "bigs", "helps", "wrongs", "last_place")


def tiebreak(*parts):
    """A stable 0..1 number from the parts (never Python's salted hash): same pair, same hour, same answer."""
    return (zlib.crc32("|".join(str(p) for p in parts).encode("utf-8")) & 0xffffffff) / 4294967296.0


def pair_key(a, b):
    return (a, b) if a <= b else (b, a)


def day_of(gt):
    return int(gt // 86400)


def blank(a, b, gt=None):
    row = {c: 0 for c in COLS}
    row.update({"a": a, "b": b, "first_gt": gt, "last_gt": gt, "status": "stranger", "status_gt": gt, "kin": "",
                "tie": "", "last_reason": "", "home_x": None, "home_y": None, "asked_gt": None, "last_place": None})
    for f in FIELDS:
        row[f] = 0.0
    return row


class SocialGraph:
    """The graph. `db` = an sqlite3 connection (the memory store's) or None for a private in-memory one."""

    def __init__(self, db=None):
        self.db = db if db is not None else sqlite3.connect(":memory:")
        self._schema()
        self.rows = {}          # (a, b) -> row dict (only rows read or made this session)
        self.by_a = {}          # a -> set of b with a row
        self.dirty = set()
        self.new_shared = []
        self.new_story = []
        self._load()

    def _schema(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS acq (a TEXT NOT NULL, b TEXT NOT NULL, first_gt REAL, last_gt REAL,
            meets INTEGER DEFAULT 0, hours_together REAL DEFAULT 0, affinity REAL DEFAULT 0,
            familiarity REAL DEFAULT 0, liking REAL DEFAULT 0, trust REAL DEFAULT 0, respect REAL DEFAULT 0,
            fear REAL DEFAULT 0, attraction REAL DEFAULT 0, status TEXT DEFAULT 'stranger', status_gt REAL,
            kin TEXT DEFAULT '', tie TEXT DEFAULT '', knows_home INTEGER DEFAULT 0, home_x REAL, home_y REAL,
            last_reason TEXT DEFAULT '', clashes INTEGER DEFAULT 0, asked_gt REAL, bigs INTEGER DEFAULT 0,
            helps INTEGER DEFAULT 0, wrongs INTEGER DEFAULT 0, last_place TEXT, PRIMARY KEY (a, b));
        CREATE INDEX IF NOT EXISTS acq_b ON acq (b);
        CREATE TABLE IF NOT EXISTS shared (id INTEGER PRIMARY KEY, a TEXT NOT NULL, b TEXT NOT NULL,
            gt REAL NOT NULL, kind TEXT NOT NULL, weight REAL NOT NULL, place TEXT);
        CREATE INDEX IF NOT EXISTS shared_pair ON shared (a, b, gt);
        CREATE TABLE IF NOT EXISTS social_story (id INTEGER PRIMARY KEY, gt REAL NOT NULL, a TEXT, b TEXT,
            kind TEXT NOT NULL, text TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS story_a ON social_story (a, gt);
        """)
        self.db.commit()

    def _load(self):
        cur = self.db.execute("SELECT " + ", ".join(COLS) + " FROM acq")
        for r in cur:
            row = dict(zip(COLS, r))
            self.rows[(row["a"], row["b"])] = row
            self.by_a.setdefault(row["a"], set()).add(row["b"])

    # ------------------------------------------------------------------ rows
    def has(self, a, b):
        return (a, b) in self.rows

    def get(self, a, b, gt=None):
        """a's row about b, made (and marked to save) on first use."""
        row = self.rows.get((a, b))
        if row is None:
            row = blank(a, b, gt)
            self.rows[(a, b)] = row
            self.by_a.setdefault(a, set()).add(b)
            self.dirty.add((a, b))
        return row

    def peek(self, a, b):
        """a's row about b or None, never made."""
        return self.rows.get((a, b))

    def known(self, a):
        """Everyone a has a row about (sorted, so loops replay)."""
        return sorted(self.by_a.get(a, ()))

    def add(self, a, b, field, delta):
        row = self.get(a, b)
        lo, hi = LIMITS[field]
        nv = max(lo, min(hi, (row[field] or 0) + delta))
        if nv != row[field]:
            row[field] = round(nv, 2)
            self.dirty.add((a, b))
        return row[field]

    def set(self, a, b, **kv):
        row = self.get(a, b)
        row.update(kv)
        self.dirty.add((a, b))
        return row

    def touch(self, a, b):
        self.dirty.add((a, b))

    def status(self, a, b):
        row = self.rows.get((a, b))
        return row["status"] if row else "stranger"

    def mutual(self, a, b):
        """The pair's status as the town sees it: a friendship needs both; one rival or enemy is enough."""
        sa, sb = self.status(a, b), self.status(b, a)
        for s in ("enemy", "rival"):
            if s in (sa, sb):
                return s
        if sa == "partner" and sb == "partner":
            return "partner"
        if sa in GOOD and sb in GOOD:
            return "close" if "close" in (sa, sb) and sa in ("close", "partner") and sb in ("close", "partner") \
                else "friend"
        if sa != "stranger" and sb != "stranger":
            return "acquaintance"
        return "stranger"

    def partner_of(self, a):
        for b in self.known(a):
            if self.rows[(a, b)]["status"] == "partner" and self.status(b, a) == "partner":
                return b
        return None

    def friends_of(self, a):
        """Mutual friends or better, best first (liking, then id)."""
        out = [b for b in self.known(a) if self.mutual(a, b) in GOOD]
        return sorted(out, key=lambda b: (-self.rows[(a, b)]["liking"], b))

    # ------------------------------------------------------------------ shared experiences and the story
    def add_shared(self, a, b, gt, kind, weight, place=None, symmetric=False):
        if symmetric:
            a, b = pair_key(a, b)
        self.new_shared.append((a, b, gt, kind, weight, place))

    def shared_between(self, a, b, since_gt=None, kinds=None):
        """[(doer, other, gt, kind, weight, place)] both ways, oldest first (saved rows and the unsaved batch)."""
        self.flush_shared()
        q = "SELECT a, b, gt, kind, weight, place FROM shared WHERE ((a = ? AND b = ?) OR (a = ? AND b = ?))"
        args = [a, b, b, a]
        if since_gt is not None:
            q += " AND gt >= ?"
            args.append(since_gt)
        rows = [tuple(r) for r in self.db.execute(q + " ORDER BY gt, id", args)]
        if kinds:
            rows = [r for r in rows if r[3] in kinds]
        return rows

    def story(self, gt, a, b, kind, text):
        self.new_story.append((gt, a, b, kind, text))

    def stories(self, who=None, limit=None):
        self.flush_story()
        q = "SELECT gt, a, b, kind, text FROM social_story"
        args = []
        if who is not None:
            q += " WHERE a = ? OR b = ?"
            args = [who, who]
        q += " ORDER BY gt, id"
        if limit:
            q += " LIMIT %d" % int(limit)
        return [tuple(r) for r in self.db.execute(q, args)]

    def recent_stories(self, who=None, n=12):
        """The last n story lines (about who, or anyone), oldest of them first (S3: the staff command /npcstories)."""
        self.flush_story()
        q = "SELECT gt, a, b, kind, text FROM social_story"
        args = []
        if who is not None:
            q += " WHERE a = ? OR b = ?"
            args = [who, who]
        q += " ORDER BY gt DESC, id DESC LIMIT %d" % max(1, int(n))
        return list(reversed([tuple(r) for r in self.db.execute(q, args)]))

    # ------------------------------------------------------------------ saving
    def flush_shared(self):
        if self.new_shared:
            self.db.executemany("INSERT INTO shared (a, b, gt, kind, weight, place) VALUES (?, ?, ?, ?, ?, ?)",
                                self.new_shared)
            self.new_shared = []

    def flush_story(self):
        if self.new_story:
            self.db.executemany("INSERT INTO social_story (gt, a, b, kind, text) VALUES (?, ?, ?, ?, ?)",
                                self.new_story)
            self.new_story = []

    def flush(self):
        """Write every changed row, the new shared rows and story lines, in one transaction."""
        if self.dirty:
            q = "INSERT OR REPLACE INTO acq (" + ", ".join(COLS) + ") VALUES (" + ", ".join("?" * len(COLS)) + ")"
            self.db.executemany(q, [tuple(self.rows[k][c] for c in COLS) for k in sorted(self.dirty)])
            self.dirty = set()
        self.flush_shared()
        self.flush_story()
        self.db.commit()

    def prune(self, gt):
        """Old shared rows go; stranger rows nobody touched for STRANGER_KEEP_DAYS go. Returns rows removed."""
        self.flush()
        cut = gt - SHARED_KEEP_DAYS * 86400
        n = self.db.execute("DELETE FROM shared WHERE gt < ?", (cut,)).rowcount
        cut2 = gt - STRANGER_KEEP_DAYS * 86400
        gone = [k for k, r in self.rows.items()
                if r["status"] == "stranger" and not r["kin"] and not r["tie"] and (r["last_gt"] or 0) < cut2]
        for k in gone:
            del self.rows[k]
            self.by_a.get(k[0], set()).discard(k[1])
        if gone:
            self.db.executemany("DELETE FROM acq WHERE a = ? AND b = ?", gone)
        self.db.commit()
        return n + len(gone)

    def forget_npc(self, npc):
        """A record that left the world for good (not a death: the dead are remembered)."""
        gone = [k for k in self.rows if npc in k]
        for k in gone:
            del self.rows[k]
            self.by_a.get(k[0], set()).discard(k[1])
            self.dirty.discard(k)
        self.by_a.pop(npc, None)
        self.db.execute("DELETE FROM acq WHERE a = ? OR b = ?", (npc, npc))
        self.db.commit()

    # ------------------------------------------------------------------ fading (the bonds.py rules)
    def fade_day(self, gt, ptype_of):
        """Once a game day: every row not in touch for bonds.GRACE_DAYS drifts one day toward its resting point,
        with the exact bonds.py rules (fade_mult by the viewer's type, partners fade at half). Attraction fades one
        point a day apart. A grudge (an enemy) keeps its liking and trust. Returns rows moved."""
        moved = 0
        for (a, b), row in sorted(self.rows.items()):
            last = row["last_gt"] if row["last_gt"] is not None else gt
            if (gt - last) / 86400.0 < bonds.GRACE_DAYS:
                continue
            bonded = row["status"] in ("close", "partner") or bool(row["kin"])
            mult = bonds.fade_mult(ptype_of(a), row, bonded)
            moves, total = bonds.drift(row, 1, mult, grudge=row["status"] == "enemy")
            for f, d in moves.items():
                row[f] = bonds.round2(row[f] + d)
            if row["attraction"] > 0 and row["status"] != "partner":
                row["attraction"] = max(0.0, row["attraction"] - 1)
                total += 1
            if total:
                moved += 1
                self.dirty.add((a, b))
        return moved
