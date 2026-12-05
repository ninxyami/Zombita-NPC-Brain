"""The Zombita social feed (our server only): what Zombita knows about how PLAYERS treat each other, as word that
reaches the NPCs. Format: Zombita Phone's discord-bot/SOCIAL_FEED_FORMAT.md (format 1), written every 10 minutes into
Zomboid/Lua/ZombitaSocial/social_YYYY-MM-DD.txt (one JSON line per event, append only, one file per UTC day).

No feed folder or no key (every public mod user): nothing happens, nothing is logged past one debug line.

Players are ids there: "p" + 12 hex of HMAC-SHA256(key, "u:" + lower(username)), key = ~/.zombita_social_key. The
engine hashes the usernames the game gives it (snapshots, events, chat) with the same key to match; it keeps only the
ids in its database and never logs a username next to one.

What NPCs get from it, and only what a believable source would tell them (a rumour, never mind-reading), far below
what an NPC saw itself:
- "people say": an NPC that meets a player, and has people to hear things from (an NPC friend, or it's sociable),
  gets ONE capped piece of evidence for its opinion (mind.py, src "word"), replaced (never added up) once a game day:
  at most WORD_MAX, a deed it saw counts 10 or more. Its reason says what people say: kind, rude, helpful, violent...
- rumour seeds: a kill, a patching-up, money given, help on a job: one NPC who knows that player (else the most
  sociable one) hears it as a rumour (Lua's ZNS_Gossip, teller "someone", certainty RUMOR_C, never enough alone for
  the kill mark), and Lua's own gossip spreads it house to house from there.
"""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import time

log = logging.getLogger("zns_brain.social")

FOLDER = "ZombitaSocial"
FILE_RE = re.compile(r"^social_\d{4}-\d{2}-\d{2}\.txt$")
ID_RE = re.compile(r"^[0-9a-f]{12}$")
PID_RE = re.compile(r"^p[0-9a-f]{12}$")
EVERY_SEC = 30            # the feed changes every 10 minutes: a look every 30 s is plenty
MAX_BYTES = 256 * 1024    # new text read per look (the rest next time): the loop never waits on it
WORD_HALF_DAYS = 14       # what people say fades over two weeks (real days: the feed's own clock)
WORD_MAX = 4.0            # the most one NPC's "people say" evidence can weigh (a seen deed: 10+)
WORD_MIN = 0.5            # below this there's nothing worth saying
RUMOR_C = {"killer": 0.4, "helped": 0.35, "gift": 0.3, "saved": 0.35}   # < RepRules.KILL_BELIEVE 0.45
SEEDS_PER_LOOK = 5
FRIEND_LIKING = 20

# (k, sub) -> (what it says about the player, how much the word counts, the rumour it seeds or None)
KINDS = {
    ("conflict", "kill"): ("violent", 1.0, "killer"),
    ("conflict", "job_stolen"): ("a thief", 0.6, None),
    ("conflict", "job_beat"): ("a rival", 0.2, None),
    ("help", "medical"): ("helpful", 0.8, "helped"),
    ("help", "money"): ("generous", 0.6, "gift"),
    ("help", "job_help"): ("helpful", 0.6, "helped"),
    ("kind", "hug"): ("kind", 0.3, None),
    ("bond", "crew"): ("a crew member", 0.2, None),
    ("bond", "recruited"): ("friendly", 0.2, None),
    ("bond", "handed_over"): ("trusted", 0.3, None),
    ("bond", "friend"): ("friendly", 0.15, None),
    ("bond", "unfriend"): ("friendly", 0.15, None),
    ("tone", "day"): ("kind", 0.5, None),            # rude when negative
    ("rep", "change"): ("well thought of", 0.3, None),
}
BAD_WORD = {"kind": "rude", "friendly": "unfriendly", "well thought of": "badly thought of", "trusted": "untrusted"}


def load_key():
    env = os.environ.get("ZOMBITA_SOCIAL_KEY")
    if env:
        return env.encode("utf-8")
    path = os.environ.get("ZOMBITA_SOCIAL_KEY_FILE") or os.path.join(os.path.expanduser("~"), ".zombita_social_key")
    try:
        with open(path, encoding="utf-8") as f:
            k = f.read().strip()
        return k.encode("utf-8") if k else None
    except OSError:
        return None


def is_player_name(who):
    return isinstance(who, str) and 0 < len(who) <= 64 and who != "zombie" and not who.startswith("ZNS_") \
        and "~" not in who


class SocialFeed:
    def __init__(self, folder, key, db, clock=time.monotonic, now=time.time):
        self.folder, self.key, self.db = folder, key, db
        self.clock, self.now = clock, now
        self.last = None
        self.names = {}          # pid -> username, in memory only (never stored, never logged)
        self.hashed = {}         # username -> pid
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS social (id TEXT PRIMARY KEY, at REAL, k TEXT, sub TEXT, a TEXT, b TEXT, w REAL,
            seeded INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS social_a ON social (a);
        CREATE TABLE IF NOT EXISTS social_pos (file TEXT PRIMARY KEY, off INTEGER, size INTEGER);
        CREATE TABLE IF NOT EXISTS social_heard (npc TEXT NOT NULL, pid TEXT NOT NULL, day INTEGER, w REAL,
            PRIMARY KEY (npc, pid));
        """)
        self.db.commit()

    @classmethod
    def open(cls, lua_dir, db, **kw):
        """The feed beside the bridge files (or ZOMBITA_SOCIAL_DIR), or None when there's no folder or no key."""
        folder = os.environ.get("ZOMBITA_SOCIAL_DIR") or os.path.join(lua_dir or "", FOLDER)
        if not os.path.isdir(folder):
            log.debug("no Zombita social feed (%s): skipped", FOLDER)
            return None
        key = load_key()
        if not key:
            log.debug("Zombita social feed without a key: skipped")
            return None
        return cls(folder, key, db, **kw)

    # ------------------------------------------------------------------ ids
    def pid(self, name):
        name = str(name or "").strip()
        if not name:
            return None
        p = self.hashed.get(name)
        if p is None:
            p = "p" + hmac.new(self.key, ("u:" + name.lower()).encode("utf-8"), hashlib.sha256).hexdigest()[:12]
            self.hashed[name] = p
            self.names[p] = name
        return p

    def saw_name(self, who):
        if is_player_name(who) and who not in self.hashed:
            self.pid(who)

    # ------------------------------------------------------------------ reading
    def poll(self, force=False):
        """New lines since the last look (at most MAX_BYTES), stored once each. Returns the new rows, or None when
        it isn't time to look yet (every EVERY_SEC)."""
        t = self.clock()
        if not force and self.last is not None and t - self.last < EVERY_SEC:
            return None
        self.last = t
        try:
            files = sorted(f for f in os.listdir(self.folder) if FILE_RE.match(f))
        except OSError:
            return []
        budget, rows = MAX_BYTES, []
        for name in files:
            if budget <= 0:
                break
            path = os.path.join(self.folder, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            pos = self.db.execute("SELECT off FROM social_pos WHERE file=?", (name,)).fetchone()
            off = pos[0] if pos else 0
            if size < off:
                off = 0                              # rewritten: read again, the ids drop the repeats
            if size == off:
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(off)
                    chunk = f.read(min(budget, size - off))
            except OSError:
                continue
            end = chunk.rfind(b"\n")
            if end < 0:
                if len(chunk) >= MAX_BYTES:
                    end = len(chunk) - 1             # one absurd line: skip it
                else:
                    continue                         # half a line: the writer isn't done, next time
            budget -= end + 1
            for raw in chunk[:end + 1].splitlines():
                row = self.parse(raw)
                if row is not None and self.store(row):
                    rows.append(row)
            self.db.execute("INSERT INTO social_pos (file, off, size) VALUES (?, ?, ?) ON CONFLICT(file) DO UPDATE "
                            "SET off=excluded.off, size=excluded.size", (name, off + end + 1, size))
        self.db.execute("DELETE FROM social_pos WHERE file NOT IN (%s)" % ",".join("?" * len(files)) if files
                        else "DELETE FROM social_pos", files)
        self.db.commit()
        if rows:
            log.info("social feed: %d new lines", len(rows))
        return rows

    @staticmethod
    def parse(raw):
        try:
            d = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(d, dict) or d.get("v") != 1 or not isinstance(d.get("id"), str) or \
                not ID_RE.match(d["id"]) or not isinstance(d.get("a"), str) or not PID_RE.match(d["a"]):
            return None
        b = d.get("b")
        if b is not None and not (isinstance(b, str) and PID_RE.match(b)):
            return None
        w, at = d.get("w"), d.get("at")
        if isinstance(w, bool) or not isinstance(w, (int, float)) or isinstance(at, bool) or \
                not isinstance(at, (int, float)):
            return None
        return {"id": d["id"], "at": float(at), "k": str(d.get("k"))[:16], "sub": str(d.get("sub"))[:24],
                "a": d["a"], "b": b, "w": max(-3.0, min(3.0, float(w)))}

    def store(self, r):
        cur = self.db.execute("INSERT OR IGNORE INTO social (id, at, k, sub, a, b, w) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (r["id"], r["at"], r["k"], r["sub"], r["a"], r["b"], r["w"]))
        return cur.rowcount > 0

    # ------------------------------------------------------------------ what people say about a player
    def word(self, pid):
        """(score -3..3, what they say most) from everything about this player, fading over WORD_HALF_DAYS."""
        now = self.now()
        tags, total = {}, 0.0
        for k, sub, w, at in self.db.execute("SELECT k, sub, w, at FROM social WHERE a=?", (pid,)):
            kind = KINDS.get((k, sub))
            if kind is None and k == "community":
                kind = ("helpful", 0.5, None)        # gas station generators: help to everyone
            if kind is None or not w:
                continue
            v = w * kind[1] * 0.5 ** (max(0.0, now - at) / 86400 / WORD_HALF_DAYS)
            total += v
            tag = kind[0] if v > 0 else BAD_WORD.get(kind[0], kind[0])
            tags[tag] = tags.get(tag, 0.0) + abs(v)
        if not tags:
            return 0.0, None
        return max(-3.0, min(3.0, total)), max(tags, key=lambda t: tags[t])

    @staticmethod
    def has_ears(rec):
        """Someone to hear things from: an NPC friend, or it's sociable (traits.sociability 50+)."""
        if ((rec.get("traits") or {}).get("sociability") or 0) >= 50:
            return True
        for who, r in (rec.get("rel") or {}).items():
            if isinstance(who, str) and who.startswith("ZNS_") and isinstance(r, dict) and \
                    (r.get("liking") or 0) >= FRIEND_LIKING:
                return True
        return False

    def heard(self, mind, npc, rec, who, day, gt):
        """It meets `who`: what people say about them, once a game day, replacing what it heard before."""
        p = self.pid(who)
        row = self.db.execute("SELECT day FROM social_heard WHERE npc=? AND pid=?", (npc, p)).fetchone()
        if row is not None and row[0] == day:
            return None
        score, tag = self.word(p)
        self.db.execute("INSERT INTO social_heard (npc, pid, day, w) VALUES (?, ?, ?, ?) ON CONFLICT(npc, pid) DO "
                        "UPDATE SET day=excluded.day, w=excluded.w", (npc, p, day, score))
        mind.db.execute("DELETE FROM evidence WHERE npc=? AND who=? AND src='word'", (npc, who))
        if abs(score) < WORD_MIN or not self.has_ears(rec):
            self.db.commit()
            mind.db.commit()
            return None
        w = WORD_MAX * score / 3
        mind.add_evidence(npc, who, w, "people say " + tag, gt, src="word")
        return w, tag

    # ------------------------------------------------------------------ rumour seeds
    def seeds(self, snaps):
        """(npc, username, kind, c) for new rumour-worthy lines about players the game has shown us."""
        out = []
        rows = self.db.execute("SELECT id, k, sub, a FROM social WHERE seeded=0 ORDER BY at").fetchall()
        for rid, k, sub, a in rows:
            kind = KINDS.get((k, sub))
            if kind is None or kind[2] is None:
                self.db.execute("UPDATE social SET seeded=1 WHERE id=?", (rid,))
                continue
            who = self.names.get(a)
            if who is None:
                continue                              # not seen in game yet: waits until it is
            npc = self.seed_npc(who, snaps)
            if npc is None:
                continue
            self.db.execute("UPDATE social SET seeded=1 WHERE id=?", (rid,))
            if any(o[1] == who and o[2] == kind[2] for o in out):
                continue
            out.append((npc, who, kind[2], RUMOR_C[kind[2]]))
            if len(out) >= SEEDS_PER_LOOK:
                break
        self.db.commit()
        return out

    @staticmethod
    def seed_npc(who, snaps):
        """The NPC that would hear it first: one that knows them best, else the most sociable one."""
        best, bs = None, None
        for npc, s in snaps.items():
            rec = s[0]
            if rec.get("alive") is False or rec.get("kind", "survivor") != "survivor":
                continue
            r = (rec.get("rel") or {}).get(who)
            sc = (1000 + (r.get("familiarity") or 0)) if isinstance(r, dict) else \
                ((rec.get("traits") or {}).get("sociability") or 0)
            if bs is None or sc > bs or (sc == bs and npc < best):
                best, bs = npc, sc
        return best


def day_of(gt):
    return int(math.floor((gt or 0) / 86400))
