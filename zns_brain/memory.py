"""Brain layer 5: long memory in a local SQLite database (stdlib), one file per server.

Lua keeps a 16-slot ring per NPC in ModData (the 10-20 outage rule: nothing big in ModData). Python keeps EVERYTHING
here instead: every bridge `event`, every free-talk line, per-person summaries, life choices. It forgets the way
people do: each memory has an importance (0..1); its strength halves over a half-life that grows with importance, and
weak, old memories are deleted. Big moments (a death, someone saving your life) never fade.

Times are GAME seconds (`gt`) from Lua's lines; hours = gt / 3600.

What goes back to Lua: short `fact` lines for the NPC's ring (see `fact_due`), so the Lua talk and the admin panel
see the highlights without the database.
"""

import json
import math
import os
import re
import sqlite3
import time

SCHEMA_VERSION = 1

# how much a kind of moment matters (0..1). Unknown kinds get DEFAULT_IMP. Deeds are scored by their name below.
KIND_IMP = {
    "death": 1.0, "turned": 1.0, "dying": 0.95, "saved": 0.9, "infected": 0.9, "bitten": 0.85, "downed": 0.8,
    "killed": 0.75, "hurt": 0.6, "home": 0.6, "arrived": 0.5, "faction": 0.55, "recovered": 0.6, "helped": 0.7,
    "gift": 0.6, "visit": 0.4, "hunted": 0.45, "saw_zombies": 0.3, "fought": 0.45, "cleared": 0.35, "loot": 0.2,
    "talk": 0.15, "chore": 0.1, "hobby": 0.1, "fished": 0.1, "woken": 0.2, "broke": 0.3, "told": 0.5,
    "life": 0.7, "chat": 0.3, "note": 0.75,
    "trade": 0.3, "request": 0.55,
    "date": 0.6, "romance": 0.8, "heartbreak": 0.85,
    "mood": 0.35,         # a moodlet started (ZNS_Mood); weighed by its points below
    "checkin": 0.6,       # what a player answered to their check-in question (ZNS_Talk, lane TALK build 9)
    # coming back from death (ZNS_Mortality "returned") and the fallen + the cast (12-12, ZNS_Fallen / ZNS_Roster):
    # its zombie marked on the map, how it came back (hunted / waited / healed), a cast member coming home or dying
    # (the death itself is the "death" row)
    "returned": 0.9, "fallenMarked": 0.9, "fallenReturned": 0.95, "rosterArrived": 0.5, "rosterDied": 0.3,
    # a boss seen (ZNS_BossReact, lane BOSSREACT 12-12): "saw the Bride at the mall, up close; held the door". Never
    # forgotten; only told about by a shout: a smaller memory
    "bossSeen": 0.9, "bossHeard": 0.5,
}
DEFAULT_IMP = 0.3
NEVER_FORGET = 0.9            # importance at or above this is never deleted
FORGET_BELOW = 0.04           # strength under this (and older than MIN_KEEP_H) is forgotten
MIN_KEEP_H = 48               # nothing is forgotten in its first two game days
MAX_EVENTS_PER_NPC = 3000     # past this the weakest go first, whatever their age
MAX_CHAT_PER_PAIR = 400       # chat lines kept per NPC + person

# deeds (ZNS_TalkData.DEEDS and the ones other files add): +1 good for the relationship, -1 bad, 0 just talk.
# Weight = how much it matters. Unknown deed names fall back to KEYWORDS.
DEEDS = {
    "talk": (0, 0.1), "introduced": (0, 0.2), "askedNeeds": (1, 0.2), "answerKind": (1, 0.25), "checkedOn": (1, 0.2),
    "visited": (1, 0.3), "answerRude": (-1, 0.35), "pestered": (-1, 0.3), "giftFood": (1, 0.55),
    "giftDrink": (1, 0.5), "giftMedicine": (1, 0.6), "giftWanted": (1, 0.55), "treatWounds": (1, 0.75),
    "savedLife": (1, 0.95), "helpedUp": (1, 0.65), "savedFromZombie": (1, 0.7), "letIn": (1, 0.55),
    "leftOutside": (-1, 0.5), "knockedDown": (-1, 0.75), "sawKill": (-1, 0.9), "shoved": (-1, 0.4),
    "hit": (-1, 0.7), "chatWarm": (1, 0.2), "chatRude": (-1, 0.3),
    # trading, gifts and requests (ZNS_TradeData.DEEDS)
    "giftLoved": (1, 0.7), "giftLiked": (1, 0.55), "giftFine": (1, 0.35), "giftDisliked": (-1, 0.35),
    "giftJunk": (-1, 0.15), "giftAgain": (0, 0.1), "traded": (0, 0.2), "tradeGenerous": (1, 0.4),
    "haggled": (-1, 0.25), "sharedLikes": (0, 0.15), "reqAccepted": (1, 0.3), "reqDeclined": (-1, 0.2),
    "reqDone": (1, 0.75), "reqGaveUp": (-1, 0.3), "reqFailed": (-1, 0.6), "giftAmmo": (1, 0.5),
    # romance (ZNS_DatingData.DEEDS)
    "flirtYes": (1, 0.3), "flirtNo": (0, 0.2), "dateGreat": (1, 0.75), "dateNice": (1, 0.55), "dateAwkward": (0, 0.3),
    "dateZombies": (1, 0.5), "dateLeft": (-1, 0.55), "becamePartners": (1, 0.95), "movedInTogether": (1, 0.9),
    "hugged": (1, 0.2), "anniversary": (1, 0.6), "brokeUp": (-1, 0.9), "justFriends": (-1, 0.4),
    "twoTiming": (-1, 0.85),
    # talk both ways (ZNS_Talk, lane TALK build 9)
    "greetWaved": (1, 0.1), "greetIgnored": (-1, 0.2), "checkAnswered": (0, 0.15),
    # 12-05 (ticket: rudie / Carla Pruitt): these fell to the keyword match below and came out as HARM ("knock" for
    # knockedDown, "kill" inside askedSkills, "hit" inside sxJokeHit), so knocking on a door, asking about skills and
    # a joke that landed fed a grudge. tests/test_deed_signs_1205.py checks every deed in the mod's data against Lua.
    "knockedOnTheirDoor": (0, 0.15), "askedSkills": (0, 0.15),
    # social acts (ZNS_SocialActsData.DEEDS)
    "sxJokeHit": (1, 0.25), "sxJokeFlat": (-1, 0.1), "sxTeaseHit": (1, 0.25), "sxTeaseHurt": (-1, 0.4),
    "sxArgue": (-1, 0.4), "sxArgueFold": (-1, 0.45), "sxArgueCalm": (-1, 0.15), "comforted": (1, 0.45),
    "sxInterestShared": (1, 0.3), "sxInterestCurious": (0, 0.2), "sxInterestBored": (0, 0.1),
    # conversation mood (lane L1 12-12): talking shop and a check-up ("kill" inside sxSkill* fell to the keyword
    # match as harm), the end of a good or an ugly talk, pranks between NPC friends
    "sxSkillShared": (1, 0.3), "sxSkillTip": (1, 0.25), "sxCheckUp": (1, 0.3),
    "tmGoodTalk": (1, 0.25), "tmBadTalk": (-1, 0.3), "prankLaughed": (1, 0.2), "prankAnnoyed": (-1, 0.1),
    # the fallen (ZNS_TalkData, 12-12): broughtBack = trust 20, liking 15, debt 20 (more than savedLife) for putting
    # its zombie down; broughtFriendBack = trust 3, liking 5 from a friend of the one brought back. Before these rows
    # both fell to the keyword match as neutral talk (0, 0.2)
    "broughtBack": (1, 0.95), "broughtFriendBack": (1, 0.35),
}
GOOD_WORDS = ("gift", "help", "save", "fed", "shelter", "letin", "host", "treat", "heal", "trade", "kind", "joined",
              "warm", "thank", "rescue")
BAD_WORDS = ("hit", "shov", "rude", "leftout", "leftbehind", "letdown", "turnedaway", "knock", "kill", "steal",
             "hurt", "attack", "abandon", "parted", "insult")

HARM_KINDS = {"hurt"}         # events (not deeds) that are someone hurting the NPC, when `who` is a person


def deed_value(name):
    """(+1 / 0 / -1, weight) for a deed name."""
    if name in DEEDS:
        return DEEDS[name]
    low = (name or "").lower()
    for w in BAD_WORDS:
        if w in low:
            return (-1, 0.5)
    for w in GOOD_WORDS:
        if w in low:
            return (1, 0.5)
    return (0, 0.2)


def importance(kind, who=None, text=None):
    if kind == "deed":
        return deed_value(text)[1]
    imp = KIND_IMP.get(kind, DEFAULT_IMP)
    if kind == "mood":
        return mood_importance(text, imp)
    if who is not None and kind in HARM_KINDS and who != "zombie":
        imp = max(imp, 0.7)       # hurt by a person matters more than by a zombie
    return imp


MOOD_TAG = re.compile(r"\[([a-z]+) (-?[0-9.]+)\]$")


def mood_importance(text, default=0.35):
    """A moodlet event's text ends in "[emotion points]" (ZNS_MoodLife.toBridge): grief at -20 matters a lot more
    than a nice chat at +4. 0.2 + |points| / 40, at most 0.8; grieving and scared ones at least 0.5."""
    m = MOOD_TAG.search(text) if isinstance(text, str) else None
    if m is None:
        return default
    imp = min(0.8, 0.2 + abs(float(m.group(2))) / 40)
    if m.group(1) in ("grieving", "scared"):
        imp = max(imp, 0.5)
    return imp


def half_life_h(imp):
    """Game hours for a memory's strength to halve: a chat about the weather ~ a day, a gift ~ two weeks."""
    return 12 + 400 * imp * imp


def strength(imp, age_h):
    if imp >= NEVER_FORGET:
        return imp
    return imp * math.pow(0.5, max(0.0, age_h) / half_life_h(imp))


def own_death(kind, text):
    """ZNS_Health sends "death" for the NPC that died (text "died (cause)...") AND for everyone who knew or saw it
    ("X is dead"): only the first is this NPC's own death."""
    return kind == "death" and (not isinstance(text, str) or text.startswith("died"))


def is_person(who):
    """Players and NPCs are people; 'zombie' and nil are not."""
    return isinstance(who, str) and who != "" and who != "zombie"


WORD_RE = re.compile(r"[a-z0-9']+")
STOP = set("the a an and or but if to of in on at for with is are was were be been am i you he she it we they me my "
           "your his her its our their this that there here what who how why when where do does did not no yes so "
           "just really very can could would should will im youre dont its ok okay hey hi hello".split())


def words(text):
    return {w for w in WORD_RE.findall((text or "").lower()) if w not in STOP and len(w) > 2}


LEGACY_FILE = "zns_memory.db"   # the one file of every save before 11-26; the first world that runs keeps it


def world_slug(world):
    """A world id (Lua's head, ZNS_Bridge B.worldId) made safe for a file name, or None."""
    if not isinstance(world, str) or not world:
        return None
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", world)[:48]
    return slug or None


def file_world(path):
    """The world a memory file belongs to (its meta 'world'), None if it has none, or False if it can't be read."""
    if not os.path.exists(path):
        return None
    try:
        db = sqlite3.connect(path)
        try:
            row = db.execute("SELECT v FROM meta WHERE k = 'world'").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return False
    return row[0] if row else None


def path_for_world(folder, world):
    """The memory file for this world (sweep 11-20 #16: NPC ids like ZNS_1 repeat across saves and wipes, so one
    shared file gave a new NPC another world's notes, promises and places). No world (an older mod) = the shared
    file. A world uses zns_memory_<world>.db; the first world that comes along keeps the shared file if nobody owns
    it yet, so the memory of the world that was running before this change stays with it."""
    legacy = os.path.join(folder, LEGACY_FILE)
    slug = world_slug(world)
    if slug is None:
        return legacy
    own = os.path.join(folder, "zns_memory_%s.db" % slug)
    if os.path.exists(own):
        return own
    if os.path.exists(legacy) and file_world(legacy) in (None, world):
        return legacy
    return own


def when_words(age_h):
    if age_h < 1:
        return "just now"
    if age_h < 6:
        return "a few hours ago"
    if age_h < 24:
        return "earlier today"
    if age_h < 48:
        return "yesterday"
    if age_h < 24 * 7:
        return "%d days ago" % int(age_h // 24)
    return "a while back"


class MemoryStore:
    """All of layer 5. One sqlite3 connection, used only from the brain's main thread (chat workers get plain data)."""

    def __init__(self, path=":memory:", clock=time.time):
        self.path = path
        self.clock = clock
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._schema()

    def close(self):
        self.db.close()

    def world(self):
        row = self.db.execute("SELECT v FROM meta WHERE k = 'world'").fetchone()
        return row["v"] if row else None

    def claim_world(self, world):
        """Mark this file as that world's (path_for_world reads it). An owned file is never taken over."""
        if not isinstance(world, str) or not world or self.world() is not None:
            return False
        self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('world', ?)", (world,))
        self.db.commit()
        return True

    def _schema(self):
        c = self.db
        c.executescript("""
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, gt REAL NOT NULL,
            kind TEXT NOT NULL, who TEXT, text TEXT, imp REAL NOT NULL, x REAL, y REAL);
        CREATE INDEX IF NOT EXISTS ev_npc ON events (npc, gt);
        CREATE INDEX IF NOT EXISTS ev_who ON events (npc, who, gt);
        CREATE TABLE IF NOT EXISTS npcs (npc TEXT PRIMARY KEY, name TEXT, kind TEXT, alive INTEGER, gt REAL,
            rec TEXT, ctx TEXT);
        CREATE TABLE IF NOT EXISTS people (npc TEXT NOT NULL, who TEXT NOT NULL, first_gt REAL, last_gt REAL,
            first_sign INTEGER DEFAULT 0, impression_sent INTEGER DEFAULT 0, good INTEGER DEFAULT 0,
            bad INTEGER DEFAULT 0, talks INTEGER DEFAULT 0, chats INTEGER DEFAULT 0, gifts INTEGER DEFAULT 0,
            grudge REAL DEFAULT 0, gratitude REAL DEFAULT 0, mood_gt REAL DEFAULT 0, summary TEXT,
            nudge_day INTEGER DEFAULT -1, nudge_used REAL DEFAULT 0, PRIMARY KEY (npc, who));
        CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, who TEXT NOT NULL,
            gt REAL NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, imp REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS chat_pair ON chat (npc, who, gt);
        CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, who TEXT, gt REAL NOT NULL,
            text TEXT NOT NULL, imp REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS notes_pair ON notes (npc, who);
        CREATE TABLE IF NOT EXISTS life (id INTEGER PRIMARY KEY, npc TEXT NOT NULL, choice TEXT NOT NULL,
            gt REAL NOT NULL, detail TEXT);
        CREATE INDEX IF NOT EXISTS life_npc ON life (npc, choice, gt);
        CREATE TABLE IF NOT EXISTS pairs (a TEXT NOT NULL, b TEXT NOT NULL, gt REAL NOT NULL, PRIMARY KEY (a, b));
        CREATE TABLE IF NOT EXISTS facts (npc TEXT NOT NULL, key TEXT NOT NULL, gt REAL NOT NULL,
            PRIMARY KEY (npc, key));
        """)
        c.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
        c.commit()

    # ------------------------------------------------------------------ writing
    def note_snapshot(self, rec, ctx, gt):
        """Latest known state per NPC (life choices and chat prompts read it; also where it stood for events)."""
        rec = dict(rec)
        self.db.execute(
            "INSERT INTO npcs (npc, name, kind, alive, gt, rec, ctx) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(npc) DO UPDATE SET name=excluded.name, kind=excluded.kind, alive=excluded.alive, "
            "gt=excluded.gt, rec=excluded.rec, ctx=excluded.ctx",
            (rec["id"], rec.get("name"), rec.get("kind"), 0 if rec.get("alive") is False else 1, gt,
             json.dumps(rec, separators=(",", ":")), json.dumps(ctx or {}, separators=(",", ":"))))
        self.db.commit()

    def npc(self, npc):
        row = self.db.execute("SELECT * FROM npcs WHERE npc = ?", (npc,)).fetchone()
        if row is None:
            return None
        return {"id": npc, "name": row["name"], "kind": row["kind"], "alive": bool(row["alive"]), "gt": row["gt"],
                "rec": json.loads(row["rec"] or "{}"), "ctx": json.loads(row["ctx"] or "{}")}

    def npcs(self, alive_only=True):
        q = "SELECT npc FROM npcs" + (" WHERE alive = 1" if alive_only else "") + " ORDER BY npc"
        return [r["npc"] for r in self.db.execute(q)]

    def add_event(self, npc, gt, kind, who=None, text=None, imp=None):
        """Store one bridge event. Returns its importance."""
        if imp is None:
            imp = importance(kind, who, text)
        pos = self.db.execute("SELECT rec FROM npcs WHERE npc = ?", (npc,)).fetchone()
        x = y = None
        if pos is not None:
            r = json.loads(pos["rec"] or "{}")
            x, y = r.get("x"), r.get("y")
        self.db.execute("INSERT INTO events (npc, gt, kind, who, text, imp, x, y) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (npc, gt, kind, who, text, imp, x, y))
        if own_death(kind, text):
            self.db.execute("UPDATE npcs SET alive = 0 WHERE npc = ?", (npc,))
        self.db.commit()
        return imp

    def person(self, npc, who):
        """The per-person row (made on first use)."""
        row = self.db.execute("SELECT * FROM people WHERE npc = ? AND who = ?", (npc, who)).fetchone()
        if row is None:
            self.db.execute("INSERT INTO people (npc, who) VALUES (?, ?)", (npc, who))
            row = self.db.execute("SELECT * FROM people WHERE npc = ? AND who = ?", (npc, who)).fetchone()
        return dict(row)

    def save_person(self, p):
        cols = [k for k in p if k not in ("npc", "who")]
        self.db.execute("UPDATE people SET " + ", ".join(k + " = ?" for k in cols) + " WHERE npc = ? AND who = ?",
                        [p[k] for k in cols] + [p["npc"], p["who"]])
        self.db.commit()

    def people(self, npc):
        return [dict(r) for r in self.db.execute("SELECT * FROM people WHERE npc = ? ORDER BY last_gt DESC", (npc,))]

    def add_chat(self, npc, who, gt, role, text, imp=None):
        """One free-talk line. role = 'player' (what they said) or 'npc' (its answer)."""
        if imp is None:
            imp = chat_importance(text) if role == "player" else 0.15
        self.db.execute("INSERT INTO chat (npc, who, gt, role, text, imp) VALUES (?, ?, ?, ?, ?, ?)",
                        (npc, who, gt, role, text, imp))
        n = self.db.execute("SELECT COUNT(*) FROM chat WHERE npc = ? AND who = ?", (npc, who)).fetchone()[0]
        if n > MAX_CHAT_PER_PAIR:
            self.db.execute("DELETE FROM chat WHERE id IN (SELECT id FROM chat WHERE npc = ? AND who = ? "
                            "ORDER BY imp ASC, gt ASC LIMIT ?)", (npc, who, n - MAX_CHAT_PER_PAIR))
        self.db.commit()

    def add_note(self, npc, who, gt, text, imp=0.75):
        """Something worth remembering from a conversation ("their sister is in Louisville"). Same note twice = once."""
        text = text.strip()
        if not text:
            return False
        dup = self.db.execute("SELECT id FROM notes WHERE npc = ? AND who IS ? AND lower(text) = lower(?)",
                              (npc, who, text)).fetchone()
        if dup is not None:
            self.db.execute("UPDATE notes SET gt = ? WHERE id = ?", (gt, dup["id"]))
            self.db.commit()
            return False
        self.db.execute("INSERT INTO notes (npc, who, gt, text, imp) VALUES (?, ?, ?, ?, ?)", (npc, who, gt, text, imp))
        self.db.commit()
        return True

    def log_life(self, npc, choice, gt, detail=None):
        self.db.execute("INSERT INTO life (npc, choice, gt, detail) VALUES (?, ?, ?, ?)", (npc, choice, gt, detail))
        self.db.commit()

    def last_life(self, npc, choice=None):
        if choice is None:
            row = self.db.execute("SELECT MAX(gt) FROM life WHERE npc = ?", (npc,)).fetchone()
        else:
            row = self.db.execute("SELECT MAX(gt) FROM life WHERE npc = ? AND choice = ?", (npc, choice)).fetchone()
        return row[0]

    def pair(self, a, b, gt):
        lo, hi = sorted((a, b))
        self.db.execute("INSERT OR IGNORE INTO pairs (a, b, gt) VALUES (?, ?, ?)", (lo, hi, gt))
        self.db.commit()

    def partner(self, npc):
        row = self.db.execute("SELECT a, b FROM pairs WHERE a = ? OR b = ?", (npc, npc)).fetchone()
        if row is None:
            return None
        return row["b"] if row["a"] == npc else row["a"]

    def unpair(self, npc):
        self.db.execute("DELETE FROM pairs WHERE a = ? OR b = ?", (npc, npc))
        self.db.commit()

    # ------------------------------------------------------------------ reading
    def events(self, npc, since_gt=None, kinds=None, who=None, limit=200):
        q, args = "SELECT * FROM events WHERE npc = ?", [npc]
        if since_gt is not None:
            q += " AND gt >= ?"
            args.append(since_gt)
        if who is not None:
            q += " AND who = ?"
            args.append(who)
        if kinds:
            q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args.extend(sorted(kinds))
        q += " ORDER BY gt DESC, id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.db.execute(q, args)]

    def strongest(self, npc, now_gt, who=None, limit=5):
        """The memories that stand out most right now (importance faded by age), strongest first."""
        rows = self.events(npc, who=who, limit=500)
        now_h = now_gt / 3600.0
        scored = [(strength(r["imp"], now_h - r["gt"] / 3600.0), r) for r in rows if r["kind"] not in ("talk",)]
        scored.sort(key=lambda s: (-s[0], -s[1]["gt"]))
        return [r for _, r in scored[:limit]]

    def recent_chat(self, npc, who, limit=6):
        rows = self.db.execute("SELECT * FROM chat WHERE npc = ? AND who = ? ORDER BY gt DESC, id DESC LIMIT ?",
                               (npc, who, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def related_chat(self, npc, who, text, now_gt, limit=3, skip_ids=()):
        """Older things this person said that share words with what they say now (cheap recall, no embeddings)."""
        want = words(text)
        if not want:
            return []
        out = []
        now_h = now_gt / 3600.0
        for r in self.db.execute("SELECT * FROM chat WHERE npc = ? AND who = ? AND role = 'player' "
                                 "ORDER BY gt DESC LIMIT 400", (npc, who)):
            if r["id"] in skip_ids:
                continue
            overlap = len(want & words(r["text"]))
            if overlap:
                out.append((overlap + strength(r["imp"], now_h - r["gt"] / 3600.0), dict(r)))
        out.sort(key=lambda s: -s[0])
        return [r for _, r in out[:limit]]

    def notes(self, npc, who=None, limit=6):
        rows = self.db.execute("SELECT * FROM notes WHERE npc = ? AND (who IS ? OR ? IS NULL) "
                               "ORDER BY imp DESC, gt DESC LIMIT ?", (npc, who, who, limit)).fetchall()
        return [dict(r) for r in rows]

    def gift_tastes(self, npc, who=None):
        """What gifts showed about this NPC (ZNS_TradeGifts sends "gift" events "Base.Type:tier"):
        {"loved": [...], "liked": [...], "disliked": [...], "count": n}, from one person or everyone."""
        out = {"loved": [], "liked": [], "disliked": [], "count": 0}
        for r in self.events(npc, who=who, kinds=("gift",), limit=500):
            text = r.get("text") or ""
            if ":" not in text:
                continue
            item, tier = text.rsplit(":", 1)
            out["count"] += 1
            key = {"loved": "loved", "liked": "liked", "disliked": "disliked", "junk": "disliked"}.get(tier)
            if key and item not in out[key]:
                out[key].append(item)
        return out

    def request_record(self, npc, who):
        """How this person did with the NPC's requests ("request" events "done:food", "failed:medicine", ...)."""
        out = {"asked": 0, "accepted": 0, "done": 0, "failed": 0, "declined": 0, "gaveUp": 0}
        for r in self.events(npc, who=who, kinds=("request",), limit=300):
            step = (r.get("text") or "").split(":", 1)[0]
            if step in out:
                out[step] += 1
        return out

    # ------------------------------------------------------------------ summaries
    def person_summary(self, npc, who, now_gt):
        """One plain line about what this NPC remembers of a person, e.g.
        'Nin: met 3 days ago; talked 5 times; gave me food twice; hurt me once and I haven't forgotten it'."""
        p = self.person(npc, who)
        now_h = now_gt / 3600.0
        parts = []
        if p["first_gt"] is not None:
            parts.append("met " + when_words(now_h - p["first_gt"] / 3600.0))
        talks = (p["talks"] or 0) + (p["chats"] or 0)
        if talks:
            parts.append("talked " + times(talks))
        deeds = {}
        for r in self.events(npc, who=who, kinds=("deed",), limit=300):
            deeds[r["text"]] = deeds.get(r["text"], 0) + 1
        for name, phrase in DEED_PHRASES:
            if deeds.get(name):
                parts.append(phrase + " " + times(deeds[name]))
        hurts = len(self.events(npc, who=who, kinds=("hurt",), limit=100))
        if hurts:
            parts.append("hurt me " + times(hurts))
        if (p["grudge"] or 0) >= 1:
            parts.append("I haven't forgotten what they did")
        elif (p["gratitude"] or 0) >= 1:
            parts.append("I owe them")
        line = who + ": " + ("; ".join(parts) if parts else "barely know them")
        p["summary"] = line
        self.save_person(p)
        return line

    def npc_summary(self, npc, now_gt, limit=4):
        """The NPC's own story in a few short lines (the strongest memories, newest first among equals)."""
        now_h = now_gt / 3600.0
        out = []
        for r in self.strongest(npc, now_gt, limit=limit):
            out.append(event_line(r) + " (" + when_words(now_h - r["gt"] / 3600.0) + ")")
        return out

    # ------------------------------------------------------------------ forgetting
    def forget(self, now_gt):
        """Delete faded memories. Returns how many went. Call about once a game hour."""
        now_h = now_gt / 3600.0
        gone = 0
        rows = self.db.execute("SELECT id, imp, gt FROM events WHERE imp < ? AND gt < ?",
                               (NEVER_FORGET, (now_h - MIN_KEEP_H) * 3600.0)).fetchall()
        drop = [r["id"] for r in rows if strength(r["imp"], now_h - r["gt"] / 3600.0) < FORGET_BELOW]
        for i in range(0, len(drop), 500):
            chunk = drop[i:i + 500]
            self.db.execute("DELETE FROM events WHERE id IN (%s)" % ",".join("?" * len(chunk)), chunk)
        gone += len(drop)
        rows = self.db.execute("SELECT id, imp, gt FROM chat WHERE gt < ?",
                               ((now_h - MIN_KEEP_H) * 3600.0,)).fetchall()
        drop = [r["id"] for r in rows if strength(r["imp"], now_h - r["gt"] / 3600.0) < FORGET_BELOW]
        for i in range(0, len(drop), 500):
            chunk = drop[i:i + 500]
            self.db.execute("DELETE FROM chat WHERE id IN (%s)" % ",".join("?" * len(chunk)), chunk)
        gone += len(drop)
        for row in self.db.execute("SELECT npc, COUNT(*) AS n FROM events GROUP BY npc HAVING n > ?",
                                   (MAX_EVENTS_PER_NPC,)).fetchall():
            extra = row["n"] - MAX_EVENTS_PER_NPC
            self.db.execute("DELETE FROM events WHERE id IN (SELECT id FROM events WHERE npc = ? AND imp < ? "
                            "ORDER BY imp ASC, gt ASC LIMIT ?)", (row["npc"], NEVER_FORGET, extra))
            gone += extra
        # grudges and gratitude fade too (halve every 3 game days)
        for p in self.db.execute("SELECT npc, who, grudge, gratitude, mood_gt FROM people "
                                 "WHERE grudge > 0 OR gratitude > 0").fetchall():
            age_h = now_h - (p["mood_gt"] or 0) / 3600.0
            if age_h <= 0:
                continue
            k = math.pow(0.5, age_h / 72.0)
            g, t = p["grudge"] * k, p["gratitude"] * k
            self.db.execute("UPDATE people SET grudge = ?, gratitude = ?, mood_gt = ? WHERE npc = ? AND who = ?",
                            (g if g >= 0.05 else 0, t if t >= 0.05 else 0, now_gt, p["npc"], p["who"]))
        self.db.commit()
        return gone

    # ------------------------------------------------------------------ facts back to Lua
    def fact_due(self, npc, key, now_gt, gap_h=24):
        """True (and stamped) when the fact `key` wasn't sent to this NPC within gap_h game hours."""
        row = self.db.execute("SELECT gt FROM facts WHERE npc = ? AND key = ?", (npc, key)).fetchone()
        if row is not None and now_gt - row["gt"] < gap_h * 3600:
            return False
        self.db.execute("INSERT INTO facts (npc, key, gt) VALUES (?, ?, ?) ON CONFLICT(npc, key) DO UPDATE SET "
                        "gt = excluded.gt", (npc, key, now_gt))
        self.db.commit()
        return True

    def facts_sent_since(self, npc, since_gt):
        return self.db.execute("SELECT COUNT(*) FROM facts WHERE npc = ? AND gt >= ?", (npc, since_gt)).fetchone()[0]

    def stats(self):
        q = lambda t: self.db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]  # noqa: E731
        return {t: q(t) for t in ("npcs", "events", "people", "chat", "notes", "life", "pairs")}


DEED_PHRASES = [
    ("savedLife", "saved my life"), ("treatWounds", "treated my wounds"), ("savedFromZombie", "killed a zombie by me"),
    ("helpedUp", "helped me up"), ("giftFood", "gave me food"), ("giftDrink", "gave me a drink"),
    ("giftMedicine", "gave me medicine"), ("letIn", "let me in"), ("leftOutside", "left me outside"),
    ("shoved", "shoved me"), ("hit", "hit me"), ("knockedDown", "knocked me down"),
    ("sawKill", "killed someone in front of me"), ("answerRude", "was rude to me"), ("chatRude", "was rude to me"),
    ("giftLoved", "brought me something I love"), ("giftLiked", "brought me something I like"),
    ("reqDone", "brought what I asked for"), ("reqFailed", "never brought what I asked for"),
    ("dateGreat", "took me on a lovely date"), ("dateNice", "took me on a nice date"),
    ("dateLeft", "walked off in the middle of our date"), ("becamePartners", "became my partner"),
    ("movedInTogether", "moved in with me"), ("anniversary", "remembered our anniversary"),
    ("brokeUp", "broke up with me"), ("twoTiming", "was seeing someone else behind my back"),
    ("broughtBack", "put my zombie down and brought me back"), ("broughtFriendBack", "brought a friend of mine back"),
]


def times(n):
    return "once" if n == 1 else ("twice" if n == 2 else "%d times" % n)


EVENT_WORDS = {
    "death": "someone died", "turned": "someone turned", "bitten": "I got bitten", "infected": "I got infected",
    "saved": "someone saved me", "downed": "I went down", "hurt": "I got hurt", "home": "I found a home",
    "arrived": "I came to this area", "killed": "I killed one", "recovered": "I got better", "gift": "I got a gift",
    "helped": "someone helped me", "visit": "a visit", "hunted": "a zombie came for me",
    "saw_zombies": "I saw zombies", "fought": "I fought zombies", "life": "I made a big choice",
    "trade": "a trade", "request": "a favor I asked for",
    "date": "a date", "romance": "my love life", "heartbreak": "a breakup", "lostLove": "I lost someone I loved",
    "returned": "I came back from death", "fallenMarked": "I turned and walked with the dead",
    "fallenReturned": "I came back", "rosterArrived": "I came home", "rosterDied": "I died",
    "bossSeen": "I saw a boss", "bossHeard": "someone warned me a boss was near",
}
# the fallen and the cast (ZNS_Fallen / ZNS_Roster, 12-12): key=value data in the text, told by fallen_line
STORY_KINDS = ("fallenMarked", "fallenReturned", "rosterArrived", "rosterDied")
# how I came back (ZNS_Fallen "fallenReturned" how=...)
RETURN_WORDS = {"hunted": "someone put my zombie down and I came back", "waited": "I came back on my own; nobody "
                "came for me", "healed": "I came back after being left for dead",
                "asked": "someone asked for me to be brought back, and I came back early"}


def kv_text(text):
    """ "how=hunted abandoned=1" -> dict. The last key keeps the rest of the line (a town name with spaces)."""
    out = {}
    if not isinstance(text, str):
        return out
    parts = text.split("=")
    key = parts[0].strip()
    for i in range(1, len(parts)):
        val = parts[i]
        if i < len(parts) - 1:
            val, _, nxt = val.rpartition(" ")
        else:
            nxt = ""
        if key:
            out[key] = val.strip()
        key = nxt.strip()
    return out


def event_line(r):
    kind, who, text = r["kind"], r.get("who"), r.get("text")
    if kind == "deed":
        sign, _ = deed_value(text)
        for name, phrase in DEED_PHRASES:
            if name == text:
                return (who or "someone") + " " + phrase
        return (who or "someone") + (" was good to me" if sign > 0 else (" wronged me" if sign < 0 else " talked to me"))
    if kind in STORY_KINDS:
        return fallen_line(kind, who, kv_text(text))
    base = EVENT_WORDS.get(kind, kind)
    if text and kind not in ("deed", "talk"):
        base = base + ": " + str(text)[:80]
    if is_person(who) and kind not in ("death",):
        base = base + " (" + who + ")"
    return base


def fallen_line(kind, who, f):
    """The fallen and the cast in the NPC's own words (the event text is key=value data, not words)."""
    if kind == "fallenReturned":
        how = f.get("how")
        if how == "hunted" and is_person(who):
            line = who + " put my zombie down and brought me back"
        elif how == "asked" and is_person(who):  # API 1.15 reviveEarly (ZNS_Fallen): who = the player who asked
            line = who + " asked for me to be brought back, and I came back early"
        else:
            line = RETURN_WORDS.get(how, EVENT_WORDS[kind])
        try:
            n = int(f.get("abandoned") or 0)
        except ValueError:
            n = 0
        if n >= 2:
            line += (", %d times now" if how == "waited" else "; before this, nobody came for me %d times") % n
        return line
    if kind == "rosterArrived":
        town = f.get("town")
        return "I came home" + ((" to " + town) if town and town != "nil" else "")
    if kind == "rosterDied":
        cause = f.get("cause")
        return "I died" + ((" (" + cause + ")") if cause and cause != "nil" else "")
    return EVENT_WORDS[kind]


def chat_importance(text):
    """How much a thing a player SAID is worth keeping. Plain heuristics, no model call:
    statements about themselves, people, places, plans and promises weigh more than greetings and questions."""
    t = (text or "").strip().lower()
    if not t:
        return 0.05
    imp = 0.2
    if re.search(r"\b(my|i'm|i am|i have|i've|i was|we|our|mine)\b", t):
        imp += 0.2
    if re.search(r"\b(name|sister|brother|wife|husband|mother|mom|father|dad|son|daughter|friend|kid|family|dog|cat)\b",
                 t):
        imp += 0.2
    if re.search(r"\b(live|house|base|camp|town|street|road|north|south|east|west|river|farm|store|school)\b", t):
        imp += 0.1
    if re.search(r"\b(promise|will|tomorrow|going to|gonna|later|plan|bring|need)\b", t):
        imp += 0.15
    if re.search(r"\b(sorry|thank|love|hate|kill|died|dead|bitten|lost)\b", t):
        imp += 0.15
    if t.endswith("?") and imp < 0.4:
        imp -= 0.05
    if len(t) < 12:
        imp -= 0.05
    return max(0.05, min(0.85, imp))
