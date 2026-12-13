"""Crow squads (docs/CROWS_2026-12-09.md, mod API 1.9): the engine is each squad's tactician, Lua moves them.

Crows are not townies: they never live in the world. Another mod (Zombita's jobs) or staff spawns a squad (one tag)
round a player; server/ZNS/ZNS_CrowSquad.lua sends a `crow` snapshot of each squad every ~1.5 s, and the engine
answers at once with a squad plan (bridge call fn "crow") that lives a few real seconds: the phase (stalk / hold /
lure / strike / press / regroup / retreat), one role and point per member, whom to shoot first, a lure point, the
squad's shout. No plan in time = Lua's own fallback rules (the same tactics, simpler), so a squad never freezes.

Fair by design (Nin: hard but clear): a snapshot carries only what the squad saw or heard (players the members are
aware of, the target's believed spot and how old it is, what they could see of a player: weapon, car, reloading,
zombies on them), and the map Lua's own walk and sight tests read round that believed spot (16 directions x 2
distances: open, and seen from there). The engine never knows where a player is beyond that. Crows are hard because
they are smart: they wait out of sight for a weak moment, hit together (never one by one), flank from two or three
sides, pin and push, bait zombies onto a player, block a car or a doorway, fall back hurt and regroup, and run when
the squad is broken. Every change of plan has a reason key and a shout (dialogue/crows.txt), so players can read it.

Learning (Nin 12-09: "they learn from you"): a small tactical profile per player, across raids, in the engine's
memory file (tables crow_players, crow_tactics), never in the game's ModData: hides in buildings, drives off,
fights at range or up close, fights zombies first, spots ambushes early, which side they were hit from. Each wave's
outcome teaches which tactic worked against that player; the next wave picks a counter from the profile, weighted by
what worked, with variety (a counter used in the last waves weighs less), so squads stay readable but never the same.
Profiles fade (a blend toward each new wave) and are capped (MAX_PROFILES, oldest dropped). A Pulse style summary may
seed a profile later (seed_from_pulse, behind PULSE_SEED: off, not wired).

Cost: a plan is a few dozen ring cells against at most MAX_MEMBERS members; only the newest snapshot of each squad is
planned, and a pass stops at BUDGET_MS (the rest wait one loop turn). Nothing here runs unless a squad is out.

Boss mode (lane PULSEBOSS 12-12, switch bossFights on the Lua side, ZNS_CrowBoss.lua): when Lua's snapshot carries
`bs` (one of Zombita's bosses near the squad; Lua sends it only with the switch on), the squad may take the boss on, as a
group only, with what players taught (boss_tactics.py: Pulse fights + SoUP's logs over a hand-written prior): focus
fire from the distance winners kept, kite, scatter when it charges, burn it when that works and Lua says it can
(bcap "burn"), and give it up when the model says the fight is lost (then it keeps away for BOSS_COOLDOWN_S). Phase
"boss"; the focus "@boss" means the boss of `bs`. Friendly NPCs never fight a boss (that is the boss-reactions lane).
"""

import json
import logging
import math
import random
import time
import zlib

from .boss_tactics import BossTactics

log = logging.getLogger("zns_brain.crows")

PLAN_V = 1                 # plan.v (Lua checks it)
DIRS = 16                  # = the Lua ring masks: direction i is i * 22.5 degrees (cos -> x, sin -> y)
MAX_MEMBERS = 15           # orders per plan (the bridge's call lists hold 16)
MAX_PLAYERS = 6
MAX_CLUSTERS = 8           # zombie clusters read from a snapshot
ZED_BUSY = 2               # zombies within 4 tiles of a member (zp, 12-11): it is busy with them
MAX_SQUADS = 12            # squads planned at once (the server cap is 30 crows)
BUDGET_MS = 8.0
STALE_S = 300              # real s without a snapshot: the squad is gone for us (no learning without an end line)
TTL_MIN, TTL_MAX = 2, 3     # Lua drops a plan older than 3 s anyway (ZNS_CrowSquad PLAN_MAX_MS)
PHASES = ("stalk", "hold", "lure", "strike", "press", "regroup", "retreat", "boss")   # boss: the Pulse boss lane
ROLES = ("move", "hold", "shoot", "rush", "flank", "lure", "cover", "block", "flee")
HOLD_FIRE = ("move", "hold", "lure", "cover")      # Lua: these never start a fight (self-defence aside)
BARKS = ("flank", "hold", "go", "lure", "regroup", "retreat", "focus", "breach", "car", "push")
TACTICS = ("ambush", "flank2", "flank3", "bait_zeds", "breach", "block_car", "suppress_push", "rush", "snipe", "wide")
# difficulty 1..5 (opts.difficulty / sandbox crowDifficulty): which tactics a squad knows. Stats never change.
TACTIC_MIN_DIFF = {"ambush": 1, "rush": 1, "flank2": 2, "suppress_push": 2, "snipe": 2, "flank3": 3, "breach": 3,
                   "block_car": 3, "wide": 3, "bait_zeds": 4}
# the plan hint a mod may pass (opts.plan): its tactic, tried first
PLAN_HINTS = {"ambush": "ambush", "ambush_with_zeds": "bait_zeds", "assault": "suppress_push", "siege": "breach",
              "hunt": "rush", "camp": "ambush", "snipe": "snipe", "flank": "flank3", "roadblock": "block_car"}
TRAITS = ("building", "car", "ranged", "melee", "zbusy", "spotter")
COUNTERS = {"building": ("breach", "bait_zeds"), "car": ("block_car",), "ranged": ("flank3", "rush"),
            "melee": ("snipe", "suppress_push"), "zbusy": ("bait_zeds",), "spotter": ("wide",)}
TRAIT_WORDS = {"building": "hides in buildings", "car": "drives off", "ranged": "fights at range",
               "melee": "fights up close", "zbusy": "fights zombies first", "spotter": "spots ambushes",
               "night": "comes at night", "road": "comes the same way"}
# KNOWYOU (12-12, knowyou.py): what any Crow saw of a player outside a raid, the band's book (only what was observed
# and got home alive). Its habits add two counters; its car / ranged / melee / building raise the raid profile's to
# KNOW_MUL of theirs at most. Never stats: only which tactic is picked
KNOW_COUNTERS = {"night": ("ambush", "wide"), "road": ("ambush",)}
KNOW_MUL = 0.8
TACTIC_WORDS = {"ambush": "wait for a weak moment", "flank2": "two-way flank", "flank3": "three-way flank",
                "bait_zeds": "zeds first", "breach": "breach and block the exits", "block_car": "blocked car",
                "suppress_push": "pin and push", "rush": "rush under cover", "snipe": "keep distance",
                "wide": "wide approach, unseen"}
GROUPS = {"flank2": 2, "flank3": 3, "breach": 3, "suppress_push": 2, "wide": 2}
TRAIT_ON = 0.45            # a trait at or over this is "theirs" (a counter is considered)
KEEP = 0.7                 # a trait's new value = 0.7 old + 0.3 this wave
W_MIN, W_MAX = 0.35, 1.8   # learned tactic weights against one player stay in this band
W_WIN, W_LOSS = 1.15, 0.8
VARIETY = 0.55             # a tactic used against this player in the last RECENT waves weighs this much
RECENT = 2
MAX_PROFILES = 400         # players kept; the longest unseen go first
FADE_GT = 60 * 24 * 3600   # game seconds unseen: the profile is dropped
PULSE_SEED = False         # later, behind its own switch: seed a profile from the player's Pulse style summary
ENDS = ("won", "lost", "draw", "fled", "removed")
# boss mode (ZNS_CrowBoss.lua sends `bs`; Lua's Sq.PHASES must know "boss" before it ever does)
BOSS_PHASES = ("boss",)
BOSS_FOCUS = "@boss"
BOSS_ROLES = ("burn",)      # only sent when Lua's bcap says it can (a crow carrying fire throws it at the boss)
BOSS_ENGAGE_R = 20         # tiles from the squad's middle: a boss this close may be taken on
BOSS_COOLDOWN_S = 120      # after giving one up, the squad keeps away from bosses this long
BOSS_BURN_GAP_S = 20       # one fire thrown per squad this often at most
BOSS_SCATTER = 7           # tiles: a charge scatters members this far to the side of its line


# ---------------------------------------------------------------------------------------------------------- reading
def _num(v, default=0.0, lo=None, hi=None):
    if isinstance(v, bool):
        v = 1.0 if v else 0.0
    if not isinstance(v, (int, float)) or not math.isfinite(v):
        return default
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return float(v)


def _flag(v):
    return v is True or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 1)


def _str(v, cap=64):
    return v[:cap] if isinstance(v, str) and v else None


def _mask(v):
    if not isinstance(v, str) or len(v) != DIRS or any(c not in "01" for c in v):
        return None
    return [c == "1" for c in v]


def dist(ax, ay, bx, by):
    return math.hypot(ax - bx, ay - by)


def sector(dx, dy, n=8):
    a = math.atan2(dy, dx) % (2 * math.pi)
    return int(a / (2 * math.pi / n) + 0.5) % n


class Member:
    __slots__ = ("id", "x", "y", "hp", "gun", "busy", "sees", "hurt", "zp", "zbusy")

    def __init__(self, row):
        self.id = _str(row[0], 64)
        self.x, self.y = _num(row[1]), _num(row[2])
        self.hp = _num(row[3] if len(row) > 3 else 100, 100, 0, 100)
        self.gun = _flag(row[4]) if len(row) > 4 else False
        self.busy = _flag(row[5]) if len(row) > 5 else False
        self.sees = _flag(row[6]) if len(row) > 6 else False
        self.hurt = self.hp < 50
        # 12-11: zombie pressure, an optional 8th field (an older Lua sends 7: none)
        self.zp = int(_num(row[7], 0, 0, 50)) if len(row) > 7 else 0
        self.zbusy = self.zp >= ZED_BUSY


class Seen:
    """A player as the squad knows them (only what it saw or heard)."""

    def __init__(self, r):
        self.n = _str(r.get("n"), 64)
        self.x, self.y, self.z = _num(r.get("x")), _num(r.get("y")), _num(r.get("z"))
        self.age = _num(r.get("age"), 99, 0, 9999)          # s since the squad last knew where they were
        self.seen = _flag(r.get("seen"))                    # a member sees them now
        if self.seen:
            self.age = 0.0
        self.hp = _num(r.get("hp"), -1, -1, 100)            # -1 = not seen well enough to tell
        self.rl = _flag(r.get("rl"))                        # reloading / empty gun (seen)
        self.zs = int(_num(r.get("zs"), 0, 0, 50))          # zombies on them (seen)
        self.car = _flag(r.get("car"))                      # in a vehicle (seen)
        self.out = _flag(r.get("out"))                      # just got out of a car (seen)
        self.inb = _flag(r.get("inb"))                      # inside a building (seen)
        self.wp = _str(r.get("wp"), 12) or "?"              # gun / melee / none / ? (seen)
        self.tgt = _flag(r.get("tgt"))
        self.foe = _flag(r.get("foe"))                      # fought the squad
        self.fr = int(_num(r.get("fr"), 0, 0, 20))          # other players near them (seen)

    def weak(self):
        """A moment of weakness the squad can see: reloading, busy with zombies, hurt, getting out of a car, alone."""
        if not self.seen:
            return None
        if self.rl:
            return "reloading"
        if self.zs >= 2:
            return "zombies"
        if 0 <= self.hp < 55:
            return "hurt"
        if self.out:
            return "car_exit"
        if self.fr == 0 and self.wp in ("none", "melee"):
            return "alone"
        return None


class View:
    def __init__(self, d):
        self.sid = _str(d.get("sid"), 64) or "?"
        self.wave = int(_num(d.get("wave"), 1, 1, 999))
        self.diff = int(_num(d.get("diff"), 3, 1, 5))
        self.hint = _str(d.get("plan"), 24)
        self.mode = _str(d.get("mode"), 8) or "hunt"
        self.target = _str(d.get("t"), 64)
        self.tx, self.ty, self.tz = _num(d.get("tx")), _num(d.get("ty")), _num(d.get("tz"))
        self.tk = _num(d.get("tk"), 99, 0, 9999)
        self.grace = _num(d.get("gl"), 0, 0, 999)
        self.life = _num(d.get("ll"), 999, 0, 99999)
        self.age = _num(d.get("age"), 0, 0, 99999)
        self.n0 = int(_num(d.get("n0"), 1, 1, 99))
        self.lost = int(_num(d.get("lost"), 0, 0, 99))
        self.hit = _flag(d.get("hit"))                      # the target attacked the squad before it struck
        self.hour = _num(d.get("hr"), 12, 0, 24)
        self.members = []
        for row in d.get("m") if isinstance(d.get("m"), list) else []:
            if isinstance(row, list) and len(row) >= 3 and _str(row[0]):
                self.members.append(Member(row))
            if len(self.members) >= MAX_MEMBERS:
                break
        self.players = []
        for r in d.get("p") if isinstance(d.get("p"), list) else []:
            if isinstance(r, dict) and _str(r.get("n")):
                self.players.append(Seen(r))
            if len(self.players) >= MAX_PLAYERS:
                break
        ring = d.get("ring") if isinstance(d.get("ring"), dict) else {}
        self.step = _num(ring.get("s"), 8, 3, 20)
        self.open1, self.open2 = _mask(ring.get("a")), _mask(ring.get("b"))
        self.vis1, self.vis2 = _mask(ring.get("v")), _mask(ring.get("w"))
        self.zc = []
        for row in d.get("zc") if isinstance(d.get("zc"), list) else []:
            if isinstance(row, list) and len(row) >= 3:
                self.zc.append((_num(row[0]), _num(row[1]), int(_num(row[2], 1, 1, 99))))
            if len(self.zc) >= MAX_CLUSTERS:
                break
        self.doors = []
        for row in d.get("dr") if isinstance(d.get("dr"), list) else []:
            if isinstance(row, list) and len(row) >= 2:
                self.doors.append((_num(row[0]), _num(row[1])))
        car = d.get("car")
        self.car = (_num(car[0]), _num(car[1])) if isinstance(car, list) and len(car) >= 2 else None
        # boss mode: the boss near the squad (only what members see of it) and what Lua can do about it
        bs = d.get("bs") if isinstance(d.get("bs"), dict) else None
        self.boss = None
        if bs is not None and _str(bs.get("k"), 24):
            self.boss = {"k": _str(bs.get("k"), 24), "x": _num(bs.get("x")), "y": _num(bs.get("y")),
                         "hp": _num(bs.get("hp"), -1, -1, 1), "ch": _flag(bs.get("ch")),
                         "hx": _num(bs.get("hx"), 0, -1, 1), "hy": _num(bs.get("hy"), 0, -1, 1),
                         "fi": int(_num(bs.get("fi"), 0, 0, 15)), "car": _flag(bs.get("car"))}
        cap = d.get("bcap")
        self.bcap = set(c for c in cap if isinstance(c, str)) if isinstance(cap, list) else set()

    def tgt(self):
        for p in self.players:
            if p.tgt:
                return p
        return None

    def cell(self, i, r):
        a = math.radians(i * 360.0 / DIRS)
        return self.tx + math.cos(a) * self.step * r, self.ty + math.sin(a) * self.step * r

    def open(self, i, r):
        m = self.open1 if r == 1 else self.open2
        return True if m is None else m[i]

    def visible(self, i, r):
        m = self.vis1 if r == 1 else self.vis2
        return False if m is None else m[i]


# ---------------------------------------------------------------------------------------------------------- memory
class CrowMemory:
    """Per player across raids: traits (0..1) and which tactics worked against them, in the engine's memory file."""

    def __init__(self, db):
        self.db = db
        self.cache = {}
        if db is None:
            return
        db.executescript("""
        CREATE TABLE IF NOT EXISTS crow_players (who TEXT PRIMARY KEY, waves INTEGER DEFAULT 0, traits TEXT,
            dirs TEXT, recent TEXT, gt REAL);
        CREATE TABLE IF NOT EXISTS crow_tactics (who TEXT NOT NULL, tactic TEXT NOT NULL, w REAL DEFAULT 1,
            n INTEGER DEFAULT 0, gt REAL, PRIMARY KEY (who, tactic));
        """)
        self.migrate(db)
        db.commit()

    def migrate(self, db):
        """09.1 learned under bandit_players / bandit_tactics: copied into crow_* once (the old tables are kept, never
        dropped). ALIAS: remove after Zombita 1.9.15 and the Brain swap."""
        old = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        moved = 0
        if "bandit_players" in old and db.execute("SELECT count(*) FROM crow_players").fetchone()[0] == 0:
            moved += db.execute("INSERT OR IGNORE INTO crow_players (who, waves, traits, dirs, recent, gt) "
                                "SELECT who, waves, traits, dirs, recent, gt FROM bandit_players").rowcount or 0
        if "bandit_tactics" in old and db.execute("SELECT count(*) FROM crow_tactics").fetchone()[0] == 0:
            moved += db.execute("INSERT OR IGNORE INTO crow_tactics (who, tactic, w, n, gt) "
                                "SELECT who, tactic, w, n, gt FROM bandit_tactics").rowcount or 0
        if moved:
            log.info("crows: %d learned rows copied from 09.1's bandit tables", moved)
        return moved

    def player(self, who):
        if who in self.cache:
            return self.cache[who]
        out = {"waves": 0, "traits": {t: 0.0 for t in TRAITS}, "dirs": [0] * 8, "recent": []}
        row = None
        if self.db is not None and who:
            row = self.db.execute("SELECT waves, traits, dirs, recent FROM crow_players WHERE who=?",
                                  (who,)).fetchone()
        if row is not None:
            try:
                tr = json.loads(row[1]) if row[1] else {}
                out["traits"] = {t: _num(tr.get(t), 0.0, 0, 1) for t in TRAITS}
                dirs = json.loads(row[2]) if row[2] else []
                out["dirs"] = ([int(v) for v in dirs] + [0] * 8)[:8]
                rec = json.loads(row[3]) if row[3] else []
                out["recent"] = [r for r in rec if r in TACTICS][-RECENT:]
            except (ValueError, TypeError, AttributeError):
                pass
            out["waves"] = int(row[0] or 0)
        self.cache[who] = out
        return out

    def weight(self, who, tactic):
        if self.db is None or not who:
            return 1.0
        row = self.db.execute("SELECT w FROM crow_tactics WHERE who=? AND tactic=?", (who, tactic)).fetchone()
        return row[0] if row else 1.0

    def save_wave(self, who, obs, hit_dir, tactic, gt):
        """A wave against `who` ended: traits blend toward it, the side that hurt them counts, the tactic is recent."""
        if self.db is None or not who:
            return
        p = self.player(who)
        p = {"waves": p["waves"], "traits": dict(p["traits"]), "dirs": list(p["dirs"]), "recent": list(p["recent"])}
        first = p["waves"] == 0
        for t in TRAITS:
            v = obs.get(t)
            if v is None:
                continue
            p["traits"][t] = v if first else KEEP * p["traits"][t] + (1 - KEEP) * v
        if hit_dir is not None:
            p["dirs"][hit_dir % 8] += 1
            if max(p["dirs"]) > 20:
                p["dirs"] = [v // 2 for v in p["dirs"]]
        if tactic in TACTICS:
            p["recent"] = (p["recent"] + [tactic])[-RECENT:]
        p["waves"] += 1
        self.db.execute("INSERT OR REPLACE INTO crow_players (who, waves, traits, dirs, recent, gt) VALUES "
                        "(?, ?, ?, ?, ?, ?)", (who, p["waves"], json.dumps({k: round(v, 3) for k, v in
                                                                             p["traits"].items()}),
                                               json.dumps(p["dirs"]), json.dumps(p["recent"]), gt))
        self.cache[who] = p

    def learn(self, who, tactic, outcome, gt):
        """outcome +1 (it worked: the target went down or was hurt badly), -1 (the squad was beaten), 0 nothing."""
        if self.db is None or not who or tactic not in TACTICS or outcome == 0:
            return
        row = self.db.execute("SELECT w, n FROM crow_tactics WHERE who=? AND tactic=?", (who, tactic)).fetchone()
        w, n = (row[0], row[1]) if row else (1.0, 0)
        w = max(W_MIN, min(W_MAX, w * (W_WIN if outcome > 0 else W_LOSS)))
        self.db.execute("INSERT OR REPLACE INTO crow_tactics (who, tactic, w, n, gt) VALUES (?, ?, ?, ?, ?)",
                        (who, tactic, w, n + 1, gt))

    def prune(self, gt):
        """Old profiles fade out; at most MAX_PROFILES players."""
        if self.db is None:
            return 0
        gone = self.db.execute("DELETE FROM crow_players WHERE gt < ?", (gt - FADE_GT,)).rowcount or 0
        n = self.db.execute("SELECT count(*) FROM crow_players").fetchone()[0]
        if n > MAX_PROFILES:
            gone += self.db.execute("DELETE FROM crow_players WHERE who IN (SELECT who FROM crow_players "
                                    "ORDER BY gt LIMIT ?)", (n - MAX_PROFILES,)).rowcount or 0
        self.db.execute("DELETE FROM crow_tactics WHERE who NOT IN (SELECT who FROM crow_players)")
        if gone:
            self.cache = {}
        return gone

    def seed_from_pulse(self, who, summary):
        """Later (its own switch, PULSE_SEED): a first profile from the player's Pulse style summary. Not wired."""
        if not PULSE_SEED or not who or not isinstance(summary, dict):
            return False
        obs = {t: _num(summary.get(t), None, 0, 1) for t in TRAITS if summary.get(t) is not None}
        if self.player(who)["waves"] > 0 or not obs:
            return False
        self.save_wave(who, obs, None, None, _num(summary.get("gt"), 0))
        return True

    def commit(self):
        if self.db is not None:
            self.db.commit()


# ---------------------------------------------------------------------------------------------------------- a squad
class Squad:
    """One tag's squad while it is out (RAM). A new wave = a new spawn call with the same tag."""

    def __init__(self, sid, now):
        self.sid = sid
        self.seen = now
        self.wave = 0
        self.target = None
        self.tactic = None
        self.counter = None        # (trait, tactic) the counter this wave uses, or None
        self.phase = "stalk"
        self.phase_at = now
        self.phases = []
        self.plans = 0
        self.focus = None
        self.cells = {}            # member id -> (i, r)
        self.lurer = None
        self.regrouped = False
        self.obs = {}              # who -> {snaps, building, car, ranged, melee, zbusy}
        self.hit = False
        self.strike_dir = None
        self.rng = random.Random(0)
        self.plan = None
        self.ms = 0.0
        self.why = None
        self.boss = None           # boss mode: {k, at, hp0, n0, plan, burn_at} while engaged
        self.boss_off = -1e9       # gave a boss up at (clock): keeps away BOSS_COOLDOWN_S

    def new_wave(self, v, now):
        self.wave, self.target = v.wave, v.target
        self.phase, self.phase_at, self.phases = "stalk", now, ["stalk"]
        self.plans, self.cells, self.lurer, self.regrouped, self.focus = 0, {}, None, False, None
        self.obs, self.hit, self.strike_dir, self.why = {}, False, None, None
        self.rng = random.Random(zlib.crc32(("%s#%d" % (self.sid, v.wave)).encode("utf-8")))

    def note(self, v):
        """What this snapshot shows of each player (only what was seen): the wave's habits."""
        if v.hit:
            self.hit = True
        for p in v.players:
            if not p.seen:
                continue
            o = self.obs.setdefault(p.n, {"snaps": 0, "building": 0, "car": 0, "ranged": 0, "melee": 0, "zbusy": 0})
            o["snaps"] += 1
            o["building"] += 1 if p.inb else 0
            o["car"] += 1 if p.car else 0
            o["ranged"] += 1 if p.wp == "gun" else 0
            o["melee"] += 1 if p.wp == "melee" else 0
            o["zbusy"] += 1 if p.zs >= 2 else 0

    def traits_of(self, who):
        o = self.obs.get(who)
        if not o or o["snaps"] < 2:
            return {}
        n = float(o["snaps"])
        out = {t: o[t] / n for t in ("building", "car", "ranged", "melee", "zbusy")}
        if who == self.target:
            out["spotter"] = 1.0 if self.hit else 0.0
        return out

    def set_phase(self, ph, now):
        if ph != self.phase:
            self.phase, self.phase_at = ph, now
            if not self.phases or self.phases[-1] != ph:
                self.phases.append(ph)
            return True
        return False


# ---------------------------------------------------------------------------------------------------------- the planner
def choose_tactic(v, prof, mem, who, rng):
    """The wave's tactic: the mod's hint first (when the squad knows it), else a counter to the player's habits, else a
    general one; weighted by what worked against them, less for what they saw lately. -> (tactic, (trait, tactic))"""
    known = [t for t in TACTICS if TACTIC_MIN_DIFF[t] <= v.diff]
    hint = PLAN_HINTS.get(v.hint or "")
    if hint in known:
        return hint, None
    scores = {}
    counters = {}
    traits = prof["traits"] if prof else {}
    for t in known:
        s = 1.0
        for tr in TRAITS + tuple(KNOW_COUNTERS):
            if traits.get(tr, 0) >= TRAIT_ON and t in (COUNTERS.get(tr) or KNOW_COUNTERS[tr]):
                s += 4.0 * traits[tr]
                counters[t] = tr
        if t in ("flank2", "flank3", "ambush"):
            s += 0.3
        s *= mem.weight(who, t) if who else 1.0
        if prof and t in prof["recent"]:
            s *= VARIETY
        scores[t] = s
    total = sum(scores.values())
    r = rng.random() * total
    for t in known:
        r -= scores[t]
        if r <= 0:
            return t, ((counters[t], t) if t in counters else None)
    t = known[-1]
    return t, ((counters[t], t) if t in counters else None)


class Planner:
    def __init__(self, v, sq, prof, now):
        self.v, self.sq, self.prof, self.now = v, sq, prof, now
        self.t = v.tgt()

    # ---------------------------------------------------------------- cells round the believed spot
    def cells(self, r, unseen=True):
        out = []
        v = self.v
        for i in range(DIRS):
            if v.open(i, r) and (not unseen or not v.visible(i, r)):
                out.append(i)
        return out

    def angle_of(self, x, y):
        """A point's ring direction (0..15) from the believed spot."""
        a = math.degrees(math.atan2(y - self.v.ty, x - self.v.tx)) % 360
        return int(a / (360.0 / DIRS) + 0.5) % DIRS

    def assign_cells(self, r):
        """Members to cells in 1-3 groups (never one by one: a group shares a side). The first group keeps the side
        the squad came from; the others swing round it (flanks), one of them from the side that hurt this player
        before when that was learned (and not always: the variety)."""
        v, sq = self.v, self.sq
        members = sorted(v.members, key=lambda m: m.id)
        groups = max(1, min(GROUPS.get(sq.tactic, 1 if v.diff <= 1 else 2), len(members)))
        free = self.cells(r) or self.cells(r, unseen=False) or list(range(DIRS))
        mx = sum(m.x for m in members) / len(members)
        my = sum(m.y for m in members) / len(members)
        base = self.angle_of(mx, my)
        offs = {1: [0], 2: [0, 4], 3: [0, -5, 5]}[groups]
        if groups == 2 and sq.rng.random() < 0.5:
            offs = [0, -4]
        want = [(base + o) % DIRS for o in offs]
        dirs = self.prof["dirs"] if self.prof else None
        if groups >= 2 and dirs and sum(dirs) >= 2 and sq.rng.random() < 0.6:
            want[-1] = (max(range(8), key=lambda k: dirs[k]) * 2) % DIRS
        # members by their own side, cut into the groups (neighbours stay together)
        def rel(m):
            return (self.angle_of(m.x, m.y) - base + DIRS // 2) % DIRS
        order = sorted(members, key=rel)
        out, taken = {}, {}
        for k, m in enumerate(order):
            g = min(groups - 1, k * groups // len(order))
            w = want[g]
            best = min(free, key=lambda i: (min((i - w) % DIRS, (w - i) % DIRS) + 2 * taken.get(i, 0), i))
            taken[best] = taken.get(best, 0) + 1
            out[m.id] = (best, r)
        return out

    # ---------------------------------------------------------------- the phase
    def phase(self):
        v, sq, now = self.v, self.sq, self.now
        alive = len(v.members)
        t = self.t
        since = now - sq.phase_at
        if alive <= 1 and v.lost >= 1 and v.diff >= 2:
            return "retreat", "alone"
        if v.lost * 2 >= v.n0 and alive >= 2 and v.diff >= 2 and not sq.regrouped and sq.phase in ("strike", "press"):
            sq.regrouped = True
            return "regroup", "half_lost"
        if sq.phase == "regroup":
            return ("regroup", "regrouping") if since < 12 else ("strike", "regrouped")
        if sq.phase in ("strike", "press"):
            return sq.phase, sq.why or "strike"
        if v.grace > 0:
            return ("hold" if sq.phase == "hold" else "stalk"), "grace"
        # 12-11: half the squad or more busy with zombies: no new strike yet (Lua fights them first, then the job)
        if alive >= 1 and sum(1 for m in v.members if m.zbusy) * 2 >= alive:
            return "hold", "zeds_on_us"
        engaged = any(m.busy for m in v.members)
        if v.hit or engaged:
            return self.strike_phase(), "found_us" if v.hit else "engaged"
        if t is not None and t.seen and any(dist(m.x, m.y, t.x, t.y) < 8 for m in v.members):
            return self.strike_phase(), "close"
        weak = t.weak() if t is not None else None
        patience = 8 + v.diff * 6                       # 14..38 s of waiting for a weak moment
        if sq.phase == "stalk":
            placed = sum(1 for m in v.members if self.at_cell(m)) >= max(1, (alive + 1) // 2)
            if placed or since > 20 + v.diff * 3:
                return ("lure" if sq.tactic == "bait_zeds" and v.zc else "hold"), "in_place"
            return "stalk", "approach"
        if sq.phase == "lure":
            if (t is not None and t.zs >= 2) or (t is not None and 0 <= t.hp < 60) or since > 45:
                return self.strike_phase(), "zeds_on_them"
            return "lure", "baiting"
        if weak is not None and (sq.tactic != "block_car" or weak == "car_exit" or not (t and t.car)):
            return self.strike_phase(), weak
        if since > patience and not (t is not None and t.car and sq.tactic == "block_car"):
            return self.strike_phase(), "waited"
        return "hold", "waiting"

    def strike_phase(self):
        return "press" if self.sq.tactic == "suppress_push" else "strike"

    def at_cell(self, m):
        c = self.sq.cells.get(m.id)
        if c is None:
            return False
        x, y = self.v.cell(*c)
        return dist(m.x, m.y, x, y) <= 3.5

    # ---------------------------------------------------------------- whom first
    def pick_focus(self):
        """The weakest, most hurt or most alone player in sight; whoever helps them once they do; the target first
        when nobody stands out."""
        best, bs = None, None
        for p in self.v.players:
            if not (p.seen or p.age < 6) or (p.car and not p.out):
                continue
            s = 0.0
            if p.tgt:
                s += 15
            if p.foe:
                s += 10
            if p.seen and 0 <= p.hp:
                s += (100 - p.hp) * 0.4
            if p.rl:
                s += 20
            if p.zs >= 2:
                s += 12
            if p.fr == 0:
                s += 10
            if p.inb:
                s -= 8
            s -= p.age
            if bs is None or s > bs:
                best, bs = p, s
        if best is None:
            return None
        # someone came to help the one we were on: go for the helper while they stand in the open
        cur = next((p for p in self.v.players if p.n == self.sq.focus), None)
        if cur is not None and cur.seen and best is cur:
            for p in self.v.players:
                if p is not cur and p.seen and not p.inb and dist(p.x, p.y, cur.x, cur.y) < 4 and p.wp != "gun":
                    return p.n
        return best.n

    # ---------------------------------------------------------------- orders
    def orders(self, ph):
        v, sq = self.v, self.sq
        ids, roles, xs, ys = [], [], [], []
        t = self.t
        busy_t = t is not None and t.weak() is not None
        far = self.cells(2) or self.cells(2, unseen=False)
        if not sq.cells or any(m.id not in sq.cells for m in v.members):
            sq.cells = self.assign_cells(2 if sq.tactic in ("wide", "snipe") or v.diff >= 3 else 1)
        lure_pt = None
        if ph == "lure" and v.zc:
            cx, cy, _ = max(v.zc, key=lambda z: (z[2], -dist(z[0], z[1], v.tx, v.ty)))
            lure_pt = (cx, cy)
            if sq.lurer is None or sq.lurer not in [m.id for m in v.members]:
                sq.lurer = min(v.members, key=lambda m: (m.gun is False, dist(m.x, m.y, cx, cy))).id
        members = sorted(v.members, key=lambda m: m.id)
        guns = [m for m in members if m.gun]
        for k, m in enumerate(members):
            role, pt = "hold", None
            cell = sq.cells.get(m.id)
            if ph == "stalk":
                role, pt = "move", (v.cell(*cell) if cell else None)
            elif ph == "hold":
                role, pt = "hold", None
                if sq.tactic == "block_car" and v.car is not None and k == 0:
                    role, pt = "block", v.car
                elif sq.tactic == "breach" and v.doors and k < len(v.doors):
                    role, pt = "move", v.doors[k]
            elif ph == "lure":
                if m.id == sq.lurer and lure_pt is not None:
                    role, pt = "lure", lure_pt
                else:
                    role = "hold"
            elif ph in ("strike", "press"):
                if m.zbusy:
                    role, pt = "cover", None            # 12-11: zombies on it: it deals with them where it stands
                elif m.hurt and v.diff >= 3:
                    role, pt = "cover", (v.cell(far[k % len(far)], 2) if far else None)
                elif sq.tactic == "block_car" and v.car is not None and k == 0:
                    role, pt = "block", v.car
                elif sq.tactic == "breach" and v.doors and k < len(v.doors):
                    role, pt = ("block" if k > 0 else "flank"), v.doors[k]
                elif ph == "press" and m.gun and k % 2 == 0:
                    role = "shoot"                       # pins them while the others move up
                elif ph == "press":
                    near = self.cells(1) or self.cells(1, unseen=False)
                    role, pt = "flank", (v.cell(near[(k * 5) % len(near)], 1) if near else None)
                elif not m.gun:
                    # melee only on a busy target (live test 12-09: fire from range first); no gun at all: after a moment
                    role = "rush" if (busy_t or sq.tactic == "rush" or
                                      (len(guns) == 0 and self.now - sq.phase_at > 4)) else "hold"
                elif sq.tactic == "snipe":
                    role = "shoot"
                elif sq.tactic in ("flank2", "flank3", "wide") and cell is not None and not self.at_cell(m):
                    role, pt = "flank", v.cell(*cell)
                else:
                    role = "shoot"
            elif ph == "regroup":
                role = "cover" if m.hurt else "move"
                pt = v.cell(far[(k * 3) % len(far)], 2) if far else None
            elif ph == "retreat":
                role = "flee"
            ids.append(m.id)
            roles.append(role)
            xs.append(int(round(pt[0])) if pt else 0)
            ys.append(int(round(pt[1])) if pt else 0)
        return ids, roles, xs, ys, lure_pt


BARK_OF = {"stalk": None, "hold": "hold", "lure": "lure", "strike": "go", "press": "push", "regroup": "regroup",
           "retreat": "retreat"}


class CrowBrain:
    """`crow` / `crowEnd` lines in, squad plans out (bridge call fn "crow")."""

    def __init__(self, db=None, clock=time.monotonic):
        self.mem = CrowMemory(db)
        self.knows = None          # knowyou.KnowYou (brain.py sets it): the band's book of each player
        self.bt = BossTactics.load()
        self.clock = clock
        self.squads = {}
        self.fns = {}
        self.waiting = {}
        self.pruned_gt = None
        self.stats = {"snaps": 0, "plans": 0, "ends": 0, "over_budget": 0, "bad": 0, "learned": 0, "boss_plans": 0,
                      "boss_engaged": 0, "boss_withdrawn": 0}

    def fn_of(self, npc):
        """The bridge call a squad's plan goes back as ("crow", or "bandit" for a 09.1 mod)."""
        return self.fns.get(npc, "crow")

    # ---------------------------------------------------------------- lines from Lua
    def on_snap(self, npc, msg):
        d = msg.get("d")
        if not isinstance(d, dict):
            self.stats["bad"] += 1
            return
        self.stats["snaps"] += 1
        if npc not in self.waiting and npc not in self.squads and len(self.squads) >= MAX_SQUADS:
            self.stats["bad"] += 1
            return
        self.waiting[npc] = msg
        # answer in the kind it was asked: a 09.1 mod asks "bandit" (ALIAS: remove after Zombita 1.9.15)
        self.fns[npc] = "bandit" if msg.get("type") == "bandit" else "crow"

    def on_end(self, npc, msg, gt):
        """One wave ended (Lua: every crow of the call is gone). Learn from it; the squad stays for its next wave."""
        sq = self.squads.get(npc)
        self.waiting.pop(npc, None)
        d = msg.get("d") if isinstance(msg.get("d"), dict) else {}
        how = msg.get("how") if msg.get("how") in ENDS else "draw"
        self.stats["ends"] += 1
        who = _str(d.get("t"), 64) or (sq.target if sq else None)
        tactic = _str(d.get("tac"), 24) or (sq.tactic if sq else None)
        dmg = _num(d.get("dmg"), 0, 0, 100)
        outcome = 1 if (how == "won" or dmg >= 40) else (-1 if how == "lost" and dmg < 20 else 0)
        if sq is not None and who:
            obs = sq.traits_of(who)
            self.mem.save_wave(who, obs, sq.strike_dir if dmg >= 20 else None, tactic, gt)
            for other in sq.obs:
                if other != who:
                    self.mem.save_wave(other, sq.traits_of(other), None, None, gt)
        if who and tactic in TACTICS and (sq is not None or _flag(d.get("brain"))):
            self.mem.learn(who, tactic, outcome, gt)
            if outcome != 0:
                self.stats["learned"] += 1
        if self.pruned_gt is None or gt - self.pruned_gt > 24 * 3600:
            self.pruned_gt = gt
            self.mem.prune(gt)
        self.mem.commit()
        if sq is not None:
            ctr = ("%s: %s -> %s" % (who, TRAIT_WORDS[sq.counter[0]], TACTIC_WORDS[sq.counter[1]])
                   if sq.counter else "no counter")
            log.info("crows %s wave %d vs %s ended %s: tactic %s (%s), phases %s, %d plans, lost %s of %s, dmg %d, "
                     "learned %s", npc, sq.wave, who, how, sq.tactic, ctr, ">".join(sq.phases), sq.plans,
                     d.get("lost", "?"), d.get("n", "?"), int(dmg), "+" if outcome > 0 else ("-" if outcome < 0 else "0"))
        if _flag(d.get("last")):
            self.squads.pop(npc, None)
        return how

    # ---------------------------------------------------------------- planning
    def tick(self, gt):
        out = []
        now = self.clock()
        t0 = time.perf_counter()
        for npc in sorted(self.waiting):
            if out and (time.perf_counter() - t0) * 1000 > BUDGET_MS:
                self.stats["over_budget"] += 1
                break
            msg = self.waiting.pop(npc)
            t1 = time.perf_counter()
            plan = self.plan_one(npc, msg, now)
            sq = self.squads.get(npc)
            if sq is not None:
                sq.ms += (time.perf_counter() - t1) * 1000
            if plan is not None:
                out.append((npc, plan))
        for npc in [n for n, s in self.squads.items() if now - s.seen > STALE_S]:
            self.squads.pop(npc, None)
        return out

    def with_known(self, prof, who, gt):
        """The raid profile plus what the band observed of `who` outside raids (KNOWYOU). A copy: the saved profile
        is untouched."""
        try:
            known = self.knows.traits_for(who, float(gt) / 3600.0 if isinstance(gt, (int, float)) else 0.0)
        except Exception:      # the long copy must never stop a squad's plan
            log.exception("crows: reading what the band knows of %s", who)
            return prof
        if not known:
            return prof
        prof = dict(prof) if prof else {"waves": 0, "traits": {t: 0.0 for t in TRAITS}, "dirs": [0] * 8, "recent": []}
        traits = dict(prof["traits"])
        for t in TRAITS:
            if t in known:
                traits[t] = max(traits.get(t, 0.0), KNOW_MUL * known[t])
        for t in KNOW_COUNTERS:
            traits[t] = known.get(t, 0.0)
        prof["traits"] = traits
        return prof

    def plan_one(self, npc, msg, now):
        v = View(msg["d"])
        if not v.members:
            return None
        sq = self.squads.get(npc)
        if sq is None:
            sq = Squad(npc, now)
            self.squads[npc] = sq
        sq.seen = now
        prof = self.mem.player(v.target) if v.target else None
        if v.target and self.knows is not None:
            prof = self.with_known(prof, v.target, msg.get("gt"))
        if sq.wave != v.wave or sq.tactic is None:
            sq.new_wave(v, now)
            sq.tactic, sq.counter = choose_tactic(v, prof, self.mem, v.target, sq.rng)
            log.info("crows %s wave %d vs %s: tactic %s%s (difficulty %d%s)", npc, v.wave, v.target, sq.tactic,
                     (" = counter, %s %s" % (v.target, TRAIT_WORDS[sq.counter[0]])) if sq.counter else "", v.diff,
                     (", plan " + v.hint) if v.hint else "")
        sq.note(v)
        if v.boss is not None or sq.boss is not None:
            bp = self.boss_plan(v, sq, now)
            if bp is not None:
                a = msg.get("ask")
                if isinstance(a, int) and not isinstance(a, bool) and a >= 1:
                    bp["ask"] = a
                return bp
        pl = Planner(v, sq, prof, now)
        ph, why = pl.phase()
        changed = sq.set_phase(ph, now)
        sq.why = why
        if ph in ("strike", "press") and sq.strike_dir is None and pl.t is not None and v.members:
            mx = sum(m.x for m in v.members) / len(v.members)
            my = sum(m.y for m in v.members) / len(v.members)
            sq.strike_dir = sector(mx - pl.t.x, my - pl.t.y)
        focus = pl.pick_focus() if ph in ("strike", "press", "lure", "hold") else None
        focus_changed = focus is not None and focus != sq.focus
        sq.focus = focus or sq.focus
        ids, roles, xs, ys, lure = pl.orders(ph)
        plan = {"v": PLAN_V, "sid": v.sid, "ph": ph, "why": why[:24], "tac": sq.tactic,
                "ttl": TTL_MIN if ph in ("strike", "press", "regroup") else TTL_MAX,
                "ids": ids, "r": roles, "px": xs, "py": ys}
        a = msg.get("ask")
        if isinstance(a, int) and not isinstance(a, bool) and a >= 1:
            plan["ask"] = a
        if sq.focus:
            plan["f"] = sq.focus
        if lure is not None:
            plan["lx"], plan["ly"] = int(round(lure[0])), int(round(lure[1]))
        bark = BARK_OF.get(ph) if changed else ("focus" if focus_changed and ph in ("strike", "press") else None)
        if changed and ph == "stalk" and sq.tactic in ("flank2", "flank3", "wide"):
            bark = "flank"
        if changed and ph in ("strike", "press") and sq.tactic == "breach":
            bark = "breach"
        if changed and ph == "hold" and sq.tactic == "block_car" and v.car is not None:
            bark = "car"
        if bark:
            plan["bk"] = bark
        if sq.counter:
            plan["ctr"] = ("%s: %s -> %s" % (v.target, TRAIT_WORDS[sq.counter[0]], TACTIC_WORDS[sq.counter[1]]))[:120]
        sq.plans += 1
        sq.plan = plan
        self.stats["plans"] += 1
        if changed:
            log.info("crows %s #%d %s why=%s tac=%s focus=%s n=%d lost=%d", npc, sq.plans, ph, why, sq.tactic,
                     sq.focus, len(v.members), v.lost)
        return plan

    # ---------------------------------------------------------------- boss mode
    def boss_plan(self, v, sq, now):
        """A squad near one of Zombita's bosses: take it on as a group, or not; None = the usual plan (Lua keeps the
        crows away from the boss on its own: ZNS_CrowData BOSS_AVOID_R)."""
        b = v.boss
        if b is None:                                   # the boss is gone from the snapshot: it died or got away
            if sq.boss is not None:
                log.info("crows %s: the %s is gone (%s)", sq.sid, sq.boss["k"], "fought" if sq.boss.get("hit") else "")
            sq.boss = None
            return None
        ms = v.members
        if not ms:
            return None
        mx = sum(m.x for m in ms) / len(ms)
        my = sum(m.y for m in ms) / len(ms)
        guns = sum(1 for m in ms if m.gun)
        melee = len(ms) - guns
        hp_mean = sum(m.hp for m in ms) / len(ms)
        if sq.boss is None:
            if now - sq.boss_off < BOSS_COOLDOWN_S or dist(mx, my, b["x"], b["y"]) > BOSS_ENGAGE_R:
                return None
            adv = self.bt.plan(b["k"], len(ms), guns, melee, has_fire=b["fi"] > 0 and "burn" in v.bcap,
                               has_car=b["car"] and "car" in v.bcap)
            if not adv["engage"]:
                return None
            sq.boss = {"k": b["k"], "at": now, "hp0": b["hp"], "n0": len(ms), "plan": adv, "burn_at": -1e9,
                       "hit": False}
            self.stats["boss_engaged"] += 1
            log.info("crows %s takes on the %s: %d crows (%s), odds %.2f%s, use %s", sq.sid, b["k"], len(ms),
                     adv["gear"], adv["odds"], "" if adv["trusted"] else " (prior-led)", ",".join(adv["use"]) or "-")
            changed = True
        else:
            changed = False
        st = sq.boss
        adv = st["plan"]
        if st["hp0"] < 0 <= b["hp"]:
            st["hp0"] = b["hp"]
        why = self.bt.withdraw(b["k"], st["n0"], len(ms), guns, melee, hp_mean, b["hp"], st["hp0"], now - st["at"])
        if why is not None:
            log.info("crows %s gives the %s up (%s): %d of %d left, their hp %d, its hp %s, %ds in", sq.sid, b["k"],
                     why, len(ms), st["n0"], int(hp_mean), "%.2f" % b["hp"] if b["hp"] >= 0 else "?", int(now - st["at"]))
            sq.boss, sq.boss_off = None, now
            self.stats["boss_withdrawn"] += 1
            return self.boss_orders(v, sq, "regroup", "boss_" + why, b, adv, bark="regroup")
        return self.boss_orders(v, sq, "boss", "boss_charge" if b["ch"] else "boss_" + b["k"], b, adv,
                                bark="go" if changed else None)

    def boss_orders(self, v, sq, ph, why, b, adv, bark=None):
        """Roles round the boss: shooters at the kept distance on their own side (spread), kiting back when it comes
        on; melee only where players won up close (else cover); everyone sideways off a charge's line; one fire when
        it burns and Lua can throw one; regroup = away from it, past its danger and the kept distance."""
        bx, by = b["x"], b["y"]
        use = adv["use"]
        keep = adv["keep"]
        far = max(keep, adv["danger_r"]) + 8
        st = sq.boss
        burner = None
        if ph == "boss" and st is not None and "fire" in use and "burn" in v.bcap and b["fi"] > 0 and \
                self.clock() - st["burn_at"] >= BOSS_BURN_GAP_S:
            burner = min((m for m in v.members if not m.busy), key=lambda m: dist(m.x, m.y, bx, by), default=None)
            if burner is not None:
                st["burn_at"] = self.clock()
        ids, roles, xs, ys = [], [], [], []
        for m in sorted(v.members, key=lambda m: m.id):
            d = dist(m.x, m.y, bx, by)
            ux, uy = ((m.x - bx) / d, (m.y - by) / d) if d > 0.1 else (1.0, 0.0)
            role, pt = "hold", None
            if ph == "regroup":
                role, pt = ("cover" if m.hurt else "move"), (bx + ux * far, by + uy * far)
            elif b["ch"] and ("scatter" in use or adv["charges"]):
                # sideways off its line (hx, hy = where it heads), never along it
                hx, hy = b["hx"], b["hy"]
                if hx == 0 and hy == 0:
                    hx, hy = -ux, -uy
                side = 1 if (ux * -hy + uy * hx) >= 0 else -1
                role, pt = "move", (m.x + -hy * side * BOSS_SCATTER, m.y + hx * side * BOSS_SCATTER)
            elif burner is not None and m.id == burner.id:
                role, pt = "burn", None
            elif m.gun:
                if "kite" in use and d < keep - 2:
                    role, pt = "move", (bx + ux * (keep + 3), by + uy * (keep + 3))
                elif d > keep + 4:
                    role, pt = "flank", (bx + ux * keep, by + uy * keep)
                else:
                    role = "shoot"
            elif "melee" in use and not m.hurt:
                role = "rush"
            else:
                role, pt = "cover", (bx + ux * (keep + 2), by + uy * (keep + 2))
            ids.append(m.id)
            roles.append(role)
            xs.append(int(round(pt[0])) if pt else 0)
            ys.append(int(round(pt[1])) if pt else 0)
        plan = {"v": PLAN_V, "sid": v.sid, "ph": ph, "why": why[:24], "tac": sq.tactic or "ambush", "ttl": TTL_MIN,
                "ids": ids, "r": roles, "px": xs, "py": ys, "bo": adv["odds"], "bu": use[:6]}
        if ph == "boss":
            plan["f"] = BOSS_FOCUS
        if bark:
            plan["bk"] = bark
        sq.plans += 1
        sq.plan = plan
        sq.set_phase(ph, self.clock())
        self.stats["plans"] += 1
        self.stats["boss_plans"] += 1
        return plan
