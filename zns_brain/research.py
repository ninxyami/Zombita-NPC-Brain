"""Living World P0 "Record": the research tables (docs/LIVING_WORLD_V2_2026-12-09.md Parts 2.6 and 3.5, hand-over
docs/LANE_LWP0_2026-12-12.md).

Lua (server/ZNS/ZNS_Outcome.lua) writes one line per decided outcome, world event, hour of player acts, closed
notice and daily dice census, into Zomboid/Lua/ZNS_Research/research_<date>.txt, and sends the same line here as a
bridge event of kind "research" while the engine listens. This module files those lines into the memory database
(zns_memory_<world>.db): append only, pruned (outcomes to the newest OUTCOMES_KEEP rows, the rest by age).

Players: the Lua line carries only a study code ("l" + 12 hex, keyed by a salt in the world's ModData). The bridge
event also carries the username (zns_out.txt is a short-lived file that already holds usernames); here it becomes the
Zombita social feed's player id, "p" + 12 hex of HMAC-SHA256(~/.zombita_social_key, "u:" + lower(username)) (Nin
12-12, decision 12), so the research rows join the feed's player-to-player events. Only the pair (study code, player
id) is kept (study_codes): never the name. Without the key (every public mod user) the study code is the player code.

Nothing here decides anything: the tables are read by the trainer on Nin's PC (the box only records).
"""

import hashlib
import hmac
import logging
import time

from .social_feed import load_key

log = logging.getLogger("zns_brain.research")

KIND = "research"            # the bridge event kind (ZNS_Outcome Oc.BRIDGE_KIND)
LINE_TYPES = ("out", "ev", "act", "seen", "dice", "hdr")
OUTCOMES_KEEP = 200000       # newest outcome rows kept (~40 MB at most)
KEEP_DAYS = 120              # world_events, player_acts, notice_seen, dice_census: real days kept
PRUNE_EVERY = 1000           # rows filed between two prunes
MAX_FIELDS = 48
MAX_VALUE = 80

OUT_NUM = ("gt", "x", "y", "pz", "night", "hod", "hp", "laid", "sk", "brave", "mates", "dur", "secs", "zs", "seen", "food",
           "water", "med", "p", "w", "fired")
OUT_TEXT = ("id", "src", "kind", "site", "npc", "cast", "town", "wpn", "res", "by")


def parse(text):
    """'out v=1 id=o1 ...' -> ('out', {'v': '1', 'id': 'o1', ...}), or (None, None) for anything else."""
    if not isinstance(text, str) or not text:
        return None, None
    parts = text.split()
    if not parts or parts[0] not in LINE_TYPES:
        return None, None
    fields = {}
    for p in parts[1:MAX_FIELDS + 1]:
        k, sep, v = p.partition("=")
        if sep and k:
            fields[k] = v[:MAX_VALUE]
    return parts[0], fields


def num(v):
    """A field as a number, None for "-" or anything that isn't one."""
    if v is None or v == "-" or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def text_or_none(v):
    return None if v is None or v == "-" or v == "" else v


def player_id(key, name):
    """The Zombita social feed's id for a username (social_feed.SocialFeed.pid, the same formula)."""
    return "p" + hmac.new(key, ("u:" + name.strip().lower()).encode("utf-8"), hashlib.sha256).hexdigest()[:12]


class Research:
    def __init__(self, db, key=None, now=time.time):
        self.db, self.now = db, now
        self.key = key
        self.filed = 0
        self.counts = {t: 0 for t in LINE_TYPES}
        self.rejected = 0
        self.codes = {}        # study code -> player id (memory too, so a known pair isn't written again)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS outcomes (id TEXT PRIMARY KEY, at REAL, gt REAL, src TEXT, kind TEXT, site TEXT,
            npc TEXT, cast_id TEXT, x REAL, y REAL, town TEXT, pz REAL, night INTEGER, hod INTEGER, hp REAL,
            laid INTEGER, wpn TEXT, sk REAL, brave REAL, mates INTEGER, dur REAL, secs REAL, zs INTEGER, seen INTEGER, res TEXT,
            food REAL, water REAL, med REAL, p REAL, w REAL, fired INTEGER, by_ TEXT, who TEXT DEFAULT 'npc');
        CREATE INDEX IF NOT EXISTS outcomes_site ON outcomes (site, gt);
        CREATE TABLE IF NOT EXISTS world_events (id TEXT PRIMARY KEY, at REAL, gt REAL, kind TEXT, town TEXT, x REAL,
            y REAL, actor TEXT, actor_cast TEXT, target TEXT, target_cast TEXT, player_code TEXT, cause_ids TEXT,
            site TEXT, why TEXT);
        CREATE INDEX IF NOT EXISTS world_events_kind ON world_events (kind, gt);
        CREATE INDEX IF NOT EXISTS world_events_player ON world_events (player_code);
        CREATE TABLE IF NOT EXISTS player_acts (gt INTEGER, town TEXT, player_code TEXT, what TEXT, n REAL, at REAL,
            PRIMARY KEY (gt, town, player_code, what));
        CREATE TABLE IF NOT EXISTS notice_seen (id TEXT PRIMARY KEY, at REAL, gt REAL, player_code TEXT, kind TEXT,
            town TEXT, x REAL, y REAL, ref TEXT, went INTEGER, after REAL);
        CREATE TABLE IF NOT EXISTS dice_census (boot TEXT, site TEXT, gt REAL, n INTEGER, fired INTEGER, exp REAL,
            rows INTEGER, at REAL, PRIMARY KEY (boot, site));
        CREATE TABLE IF NOT EXISTS study_codes (lc TEXT PRIMARY KEY, pid TEXT, at REAL);
        """)
        self.db.commit()

    @classmethod
    def open(cls, db, **kw):
        """The tables in the memory database, keyed by ~/.zombita_social_key when the box has one."""
        return cls(db, key=load_key(), **kw)

    @staticmethod
    def wants(msg):
        return msg.get("type") == "event" and msg.get("kind") == KIND

    # ------------------------------------------------------------------ players
    def player_code(self, lc, who):
        """The code a row is filed under: the feed's id when we have the key and the name, else Lua's study code."""
        lc = text_or_none(lc)
        if lc is None:
            return None
        pid = self.codes.get(lc)
        if pid is not None:
            return pid
        if self.key and isinstance(who, str) and who.strip():
            pid = player_id(self.key, who)
            self.codes[lc] = pid
            self.db.execute("INSERT OR IGNORE INTO study_codes (lc, pid, at) VALUES (?, ?, ?)", (lc, pid, self.now()))
            return pid
        row = self.db.execute("SELECT pid FROM study_codes WHERE lc = ?", (lc,)).fetchone()
        if row is not None:
            self.codes[lc] = row[0]
            return row[0]
        return lc

    # ------------------------------------------------------------------ filing
    def on_line(self, msg):
        """One bridge event of kind "research". Returns the line type filed, or None."""
        t, f = parse(msg.get("text"))
        if t is None:
            self.rejected += 1
            return None
        who = msg.get("who")
        try:
            if t == "out":
                self.file_out(f)
            elif t == "ev":
                self.file_event(f, who)
            elif t == "act":
                self.file_act(f, who)
            elif t == "seen":
                self.file_seen(f, who)
            elif t == "dice":
                self.file_dice(f)
            self.db.commit()
        except Exception as e:      # a bad line never stops the engine (Brain.guarded logs the rest)
            self.rejected += 1
            log.debug("research line not filed (%s): %s", e, t)
            return None
        self.counts[t] += 1
        self.filed += 1
        if self.filed % PRUNE_EVERY == 0:
            self.prune()
        return t

    def file_out(self, f):
        if text_or_none(f.get("id")) is None:
            raise ValueError("no id")
        vals = [f.get("id"), self.now()]
        vals += [num(f.get("gt"))]
        vals += [text_or_none(f.get(k)) for k in ("src", "kind", "site", "npc", "cast")]
        vals += [num(f.get(k)) for k in ("x", "y")]
        vals += [text_or_none(f.get("town"))]
        vals += [num(f.get(k)) for k in ("pz", "night", "hod", "hp", "laid")]
        vals += [text_or_none(f.get("wpn"))]
        vals += [num(f.get(k)) for k in ("sk", "brave", "mates", "dur", "secs", "zs", "seen")]
        vals += [text_or_none(f.get("res"))]
        vals += [num(f.get(k)) for k in ("food", "water", "med", "p", "w", "fired")]
        vals += [text_or_none(f.get("by"))]
        self.db.execute("INSERT OR IGNORE INTO outcomes (id, at, gt, src, kind, site, npc, cast_id, x, y, town, pz, "
                        "night, hod, hp, laid, wpn, sk, brave, mates, dur, secs, zs, seen, res, food, water, med, p, w, "
                        "fired, by_) VALUES (" + ", ".join("?" * 32) + ")", vals)

    def file_event(self, f, who):
        if text_or_none(f.get("id")) is None:
            raise ValueError("no id")
        self.db.execute(
            "INSERT OR IGNORE INTO world_events (id, at, gt, kind, town, x, y, actor, actor_cast, target, target_cast, "
            "player_code, cause_ids, site, why) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f["id"], self.now(), num(f.get("gt")), text_or_none(f.get("kind")), text_or_none(f.get("town")),
             num(f.get("x")), num(f.get("y")), text_or_none(f.get("actor")), text_or_none(f.get("acast")),
             text_or_none(f.get("target")), text_or_none(f.get("tcast")), self.player_code(f.get("pc"), who),
             text_or_none(f.get("cause")), text_or_none(f.get("site")), text_or_none(f.get("why"))))

    def file_act(self, f, who):
        pc = self.player_code(f.get("pc"), who)
        if pc is None or text_or_none(f.get("what")) is None:
            raise ValueError("no player or act")
        gt = int(num(f.get("gt")) or 0)
        n = num(f.get("n")) or 0
        self.db.execute(
            "INSERT INTO player_acts (gt, town, player_code, what, n, at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (gt, town, player_code, what) DO UPDATE SET n = n + excluded.n",
            (gt, text_or_none(f.get("town")) or "-", pc, f["what"], n, self.now()))

    def file_seen(self, f, who):
        if text_or_none(f.get("id")) is None:
            raise ValueError("no id")
        self.db.execute(
            "INSERT OR IGNORE INTO notice_seen (id, at, gt, player_code, kind, town, x, y, ref, went, after) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f["id"], self.now(), num(f.get("gt")), self.player_code(f.get("pc"), who), text_or_none(f.get("kind")),
             text_or_none(f.get("town")), num(f.get("x")), num(f.get("y")), text_or_none(f.get("ref")),
             int(num(f.get("went")) or 0), num(f.get("after"))))

    def file_dice(self, f):
        if text_or_none(f.get("site")) is None:
            raise ValueError("no site")
        self.db.execute(
            "INSERT OR REPLACE INTO dice_census (boot, site, gt, n, fired, exp, rows, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (text_or_none(f.get("boot")) or "-", f["site"], num(f.get("gt")), int(num(f.get("n")) or 0),
             int(num(f.get("fired")) or 0), num(f.get("exp")), int(num(f.get("rows")) or 0), self.now()))

    # ------------------------------------------------------------------ pruning
    def prune(self):
        cut = self.now() - KEEP_DAYS * 86400
        self.db.execute("DELETE FROM outcomes WHERE rowid <= (SELECT rowid FROM outcomes ORDER BY rowid DESC "
                        "LIMIT 1 OFFSET ?)", (OUTCOMES_KEEP,))
        for table in ("world_events", "player_acts", "notice_seen", "dice_census"):
            self.db.execute("DELETE FROM %s WHERE at < ?" % table, (cut,))
        self.db.commit()

    def describe(self):
        return "research: %d lines filed (%s), %d not filed" % (
            self.filed, ", ".join("%s %d" % (t, self.counts[t]) for t in LINE_TYPES if self.counts[t]), self.rejected)
