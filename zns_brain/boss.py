"""Boss tactics (docs/BOSS_BRAIN_2026-12-06.md, mod API 1.6): the engine plans a boss fight, Lua keeps the reflexes.

Another mod (Zombita's Witch first) owns the fight. Every ~2 s it hands the NPC System a fight snapshot
(zns.bossThink(key, d)); ZNS_BossBrain.lua sends it here as a `boss` line, and the engine answers at once with a plan
(bridge call fn "boss") that lives a few real seconds: where she walks and how (path hints for bossMove), her stance
(kite / hide / hold / lure / fallback / free), at most one action now (sing / call / wave / fade / ritual), whom her
horde and guards go for first, and short memory lines. No plan in time = the mod's own Lua rules, so she never freezes.

Fair and readable by design:
- the mod's cooldowns, caps and tells stay the mod's: a snapshot says which actions are allowed now (d.ok) and the
  engine only picks among those; the song still has its tell, the fade its mist, waves their push line
- the engine only sends her to points the snapshot says are open (d.ring masks, read by Lua's own walk test)
- every choice has a reason key (plan.why) and one compact log line when the plan changes

Memory: per player across fights (sniper / rusher / burner / car user, the sides they come from) in the engine's
memory file (tables boss_players, boss_tactics), so the next fight counters their habits. Light learning: tactics
used in a fight the boss lost lose weight against that group (and a little against everyone); tactics that hurt her
in this fight lose weight for the rest of it.

Cost: one plan is a few dozen candidate points against at most 8 players; only the newest snapshot of each boss is
planned, and a pass stops at BUDGET_MS (the rest wait one loop turn). Nothing here runs unless a mod asks.
"""

import hashlib
import json
import logging
import math
import time

log = logging.getLogger("zns_brain.boss")

PLAN_V = 1                 # plan.v: the plan format (Lua checks it)
DIRS = 16                  # = the Lua ring masks: direction i is i * 22.5 degrees (cos -> x, sin -> y, like WIT.fleePick)
MAX_PLAYERS = 8
MAX_PTS = 8
MAX_BOSSES = 4             # bosses planned at once (one per mod, two on the map today)
BUDGET_MS = 8.0            # one think pass for every boss together; past this the rest wait one loop turn
STALE_S = 120              # real s without a snapshot: the fight is over for us ("lost", habits kept, no learning)
SUMMARY_S = 60             # real s between two summary log lines per boss
TTL_MIN, TTL_MAX = 2, 8    # real seconds a plan holds
EXIT_SLACK = 1.5           # a way on that brings her at most this much nearer the nearest player still counts
MODES = ("kite", "hide", "hold", "lure", "fallback", "free")
ACTS = ("sing", "call", "wave", "fade", "ritual")
HINTS = ("closeDoors", "breakSight", "carProof", "teleport")
WAVE_KINDS = ("push", "drain", "rush", "revenge")
WEAPONS = ("gun", "shotgun", "bow", "melee", "fire", "blast", "none")
RANGED = ("gun", "shotgun", "bow")
ENDS = {"killed": -1, "escaped": 1, "timeout": 1, "lost": 0, "halt": 0}   # how a fight ended -> her outcome
W_MIN, W_MAX = 0.4, 1.6    # learned tactic weights stay in this band
W_WIN, W_LOSS = 1.08, 0.85
HABITS = ("sniper", "rusher", "burner", "car")
HABIT_KEEP = 0.6           # a habit's new value = 0.6 old + 0.4 this fight
HABIT_ON = 0.5             # a habit at or over this is "theirs"

# the profile of each boss kind: distances in tiles. "witch" first; any other kind gets "default"
PROFILES = {
    "witch": {"keep": 8, "far": 26, "step": 6, "leash": 22, "sniper_d": 12, "low": 0.5, "hide_bias": 1.0,
              "acts": ACTS},
    "default": {"keep": 6, "far": 24, "step": 6, "leash": 20, "sniper_d": 12, "low": 0.4, "hide_bias": 0.7,
                "acts": ("call", "wave", "fade")},
}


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


def _pts(v, n=MAX_PTS, extra=0):
    """[[x, y(, extra...)], ...] -> list of tuples (bad rows dropped). Accepts {x=, y=} rows too."""
    out = []
    for row in v if isinstance(v, list) else []:
        if isinstance(row, dict):
            row = [row.get("x"), row.get("y")] + [row.get(k) for k in ("s", "d", "o")[:extra]]
        if not isinstance(row, list) or len(row) < 2:
            continue
        x, y = _num(row[0], None), _num(row[1], None)
        if x is None or y is None:
            continue
        out.append(tuple([x, y] + [_num(row[2 + i], -1.0) if len(row) > 2 + i else -1.0 for i in range(extra)]))
        if len(out) >= n:
            break
    return out


def _mask(v):
    """A 16-char "0101..." ring mask -> list of bools, or None (no info)."""
    if not isinstance(v, str) or len(v) != DIRS or any(c not in "01" for c in v):
        return None
    return [c == "1" for c in v]


def dist(ax, ay, bx, by):
    return math.hypot(ax - bx, ay - by)


def seg_dist(ax, ay, bx, by, px, py):
    """Distance from p to the segment a-b, and where along it (0..1) the nearest point lies."""
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 <= 1e-9:
        return dist(ax, ay, px, py), 0.0
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return dist(ax + dx * t, ay + dy * t, px, py), t


def sector(dx, dy, n=8):
    """0..n-1: the compass slice the direction (dx, dy) falls in (0 = +x, counting toward +y)."""
    a = math.atan2(dy, dx) % (2 * math.pi)
    return int((a + math.pi / n) / (2 * math.pi / n)) % n


def group_key(names):
    """The same players (any order) = the same group; their names never leave the memory file."""
    if not names:
        return "*"
    return "g" + hashlib.sha1("|".join(sorted(names)).encode("utf-8")).hexdigest()[:12]


class Player:
    __slots__ = ("n", "x", "y", "z", "f", "wp", "am", "ac", "hp", "en", "dmg", "rd", "br", "car", "spd", "rl", "sw",
                 "fr", "d", "habit")

    def __init__(self, r, bx, by):
        self.n = _str(r.get("n"))
        self.x, self.y = _num(r.get("x")), _num(r.get("y"))
        self.z = _num(r.get("z"))
        self.f = _num(r.get("f"), -1.0)
        wp = r.get("wp")
        self.wp = wp if wp in WEAPONS else "none"
        self.am, self.ac = _num(r.get("am"), 0, 0), _num(r.get("ac"), 0, 0)
        self.hp, self.en = _num(r.get("hp"), 100, 0, 100), _num(r.get("en"), 100, 0, 100)
        self.dmg, self.rd = _num(r.get("dmg"), 0, 0), _num(r.get("rd"), 0, 0)
        self.br = _num(r.get("br"), 0, 0)
        self.car, self.spd = _flag(r.get("car")), _num(r.get("spd"), 0, 0)
        self.rl = _flag(r.get("rl")) or (self.wp in RANGED and self.am <= 0)
        self.sw, self.fr = _num(r.get("sw"), 0, 0), _num(r.get("fr"), -1)
        self.d = dist(self.x, self.y, bx, by)
        self.habit = {}

    @property
    def ranged(self):
        return self.wp in RANGED

    def busy(self):
        """Too busy to break a song: reloading, swarmed, driving, far off or out of breath."""
        return self.rl or self.sw >= 2 or self.car or self.d > 20 or self.en < 25


class View:
    """One snapshot, read defensively (the line passed protocol.check_from_lua; its insides are checked here)."""

    def __init__(self, d):
        self.kind = _str(d.get("k"), 32) or "default"
        self.prof = PROFILES.get(self.kind, PROFILES["default"])
        self.fid = _str(d.get("fid")) or "?"
        self.x, self.y, self.z = _num(d.get("x")), _num(d.get("y")), _num(d.get("z"))
        self.mhp = _num(d.get("mhp"), 100, 1)
        self.hp = _num(d.get("hp"), self.mhp, 0)
        self.pct = max(0.0, min(1.0, self.hp / self.mhp))
        self.why = _str(d.get("why"), 16) or "job"
        self.act = _str(d.get("act"), 16) or "stand"
        self.clk = _num(d.get("clk"), None) if d.get("clk") is not None else None
        self.age = _num(d.get("age"), 0, 0)
        self.inb = _flag(d.get("inb"))
        ring = d.get("ring") if isinstance(d.get("ring"), dict) else {}
        self.step = _num(ring.get("s"), self.prof["step"], 2, 20)
        self.ring_a, self.ring_b = _mask(ring.get("a")), _mask(ring.get("b"))
        self.seen_a, self.seen_b = _mask(ring.get("v")), _mask(ring.get("w"))
        self.players = []
        for r in d.get("p") if isinstance(d.get("p"), list) else []:
            if isinstance(r, dict) and _str(r.get("n")):
                self.players.append(Player(r, self.x, self.y))
        self.players.sort(key=lambda p: p.d)
        del self.players[MAX_PLAYERS:]
        g = d.get("g") if isinstance(d.get("g"), dict) else {}
        self.guards, self.guard_slots = int(_num(g.get("n"), 0, 0, 99)), int(_num(g.get("of"), 0, 0, 99))
        self.guard_pts = _pts(g.get("pts"))
        h = d.get("h") if isinstance(d.get("h"), dict) else {}
        self.horde_pts = _pts(h.get("pts"))
        self.horde = int(_num(h.get("n"), len(self.horde_pts), 0, 999))
        if h.get("cx") is not None and h.get("cy") is not None:
            self.horde_c = (_num(h.get("cx")), _num(h.get("cy")))
        elif self.horde_pts:
            self.horde_c = (sum(p[0] for p in self.horde_pts) / len(self.horde_pts),
                            sum(p[1] for p in self.horde_pts) / len(self.horde_pts))
        else:
            self.horde_c = None
        c = d.get("c") if isinstance(d.get("c"), dict) else {}
        self.corpse_pts = _pts(c.get("pts"), extra=1)
        self.corpses = int(_num(c.get("n"), len(self.corpse_pts), 0, 999))
        cur = d.get("cur") if isinstance(d.get("cur"), dict) else None
        self.curse = (_num(cur.get("x")), _num(cur.get("y")), _num(cur.get("r"), 8, 1, 60)) \
            if cur and cur.get("x") is not None and cur.get("y") is not None else None
        self.buildings = _pts(d.get("bld"), 4, extra=2)
        self.doors = _pts(d.get("dr"), 6, extra=1)
        self.fences = _pts(d.get("fn"), 6)
        self.water = _pts(d.get("wt"), 4)
        self.fires = _pts(d.get("fire"), 4)
        ok = d.get("ok") if isinstance(d.get("ok"), dict) else {}
        self.ok = {a: _flag(ok.get(a)) and a in self.prof["acts"] for a in ACTS}

    def centroid(self):
        ps = [p for p in self.players]
        if not ps:
            return None
        return sum(p.x for p in ps) / len(ps), sum(p.y for p in ps) / len(ps)

    def spread(self):
        c = self.centroid()
        if c is None or len(self.players) < 2:
            return 0.0
        return max(dist(p.x, p.y, c[0], c[1]) for p in self.players)


# ---------------------------------------------------------------------------------------------------------- memory
class BossMemory:
    """Per player across fights + learned tactic weights, in the engine's memory file (its own tables)."""

    def __init__(self, db):
        self.db = db
        if db is None:
            return
        db.executescript("""
        CREATE TABLE IF NOT EXISTS boss_players (boss TEXT NOT NULL, who TEXT NOT NULL, fights INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0, sniper REAL DEFAULT 0, rusher REAL DEFAULT 0, burner REAL DEFAULT 0,
            car REAL DEFAULT 0, dmg REAL DEFAULT 0, dirs TEXT, gt REAL, PRIMARY KEY (boss, who));
        CREATE TABLE IF NOT EXISTS boss_tactics (boss TEXT NOT NULL, grp TEXT NOT NULL, tactic TEXT NOT NULL,
            w REAL DEFAULT 1, n INTEGER DEFAULT 0, gt REAL, PRIMARY KEY (boss, grp, tactic));
        """)
        db.commit()
        self.cache = {}            # (boss, who) -> row dict (read once per fight)

    def player(self, boss, who):
        key = (boss, who)
        if key in self.cache:
            return self.cache[key]
        row = None
        if self.db is not None:
            row = self.db.execute("SELECT fights, wins, sniper, rusher, burner, car, dmg, dirs FROM boss_players "
                                  "WHERE boss=? AND who=?", (boss, who)).fetchone()
        if row is None:
            out = {"fights": 0, "wins": 0, "sniper": 0.0, "rusher": 0.0, "burner": 0.0, "car": 0.0, "dmg": 0.0,
                   "dirs": [0] * 8}
        else:
            try:
                dirs = json.loads(row[7]) if row[7] else [0] * 8
                dirs = [int(v) for v in dirs][:8] + [0] * max(0, 8 - len(dirs))
            except (ValueError, TypeError):
                dirs = [0] * 8
            out = {"fights": row[0], "wins": row[1], "sniper": row[2], "rusher": row[3], "burner": row[4],
                   "car": row[5], "dmg": row[6], "dirs": dirs}
        self.cache[key] = out
        return out

    def save_player(self, boss, who, fight_vals, dirs_add, dmg, won, gt):
        """End of a fight: habits blend toward this fight, sides counted, damage summed."""
        if self.db is None:
            return
        p = dict(self.player(boss, who))
        first = p["fights"] == 0
        for h in HABITS:
            v = fight_vals.get(h)
            if v is None:
                continue
            p[h] = v if first else HABIT_KEEP * p[h] + (1 - HABIT_KEEP) * v
        p["dirs"] = [a + b for a, b in zip(p["dirs"], dirs_add)]
        if max(p["dirs"]) > 50:
            p["dirs"] = [v // 2 for v in p["dirs"]]          # old habits fade
        p["fights"] += 1
        p["wins"] += 1 if won else 0
        p["dmg"] += dmg
        self.db.execute("INSERT OR REPLACE INTO boss_players (boss, who, fights, wins, sniper, rusher, burner, car, "
                        "dmg, dirs, gt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (boss, who, p["fights"], p["wins"], p["sniper"], p["rusher"], p["burner"], p["car"],
                         p["dmg"], json.dumps(p["dirs"]), gt))
        self.cache[(boss, who)] = p

    def weights(self, boss, grp):
        """tactic -> learned weight: this group's own if it has fought her, else everyone's, else 1."""
        out = {}
        if self.db is None:
            return out
        for g in ("*", grp):
            for tactic, w, n in self.db.execute("SELECT tactic, w, n FROM boss_tactics WHERE boss=? AND grp=?",
                                                (boss, g)):
                if n > 0:
                    out[tactic] = w
        return out

    def learn(self, boss, grp, used, outcome, pains, gt):
        """A fight ended. outcome +1 (she lived) / -1 (killed). used = {tactic: count}; pains = {tactic: extra
        damage per use over the fight's mean} (> 0 = it hurt her)."""
        if self.db is None or outcome == 0 or not used:
            return
        for g, scale in ((grp, 1.0), ("*", 0.5)):
            for tactic in used:
                row = self.db.execute("SELECT w, n FROM boss_tactics WHERE boss=? AND grp=? AND tactic=?",
                                      (boss, g, tactic)).fetchone()
                w, n = (row[0], row[1]) if row else (1.0, 0)
                f = W_WIN if outcome > 0 else W_LOSS
                if pains.get(tactic, 0) > 0:
                    f *= 0.92
                w = w * (1 + (f - 1) * scale)
                w = max(W_MIN, min(W_MAX, w))
                self.db.execute("INSERT OR REPLACE INTO boss_tactics (boss, grp, tactic, w, n, gt) VALUES "
                                "(?, ?, ?, ?, ?, ?)", (boss, g, tactic, w, n + 1, gt))

    def commit(self):
        if self.db is not None:
            self.db.commit()


# ---------------------------------------------------------------------------------------------------------- a fight
class Fight:
    """What the engine keeps while one fight runs (in RAM; the memory file only at its end)."""

    def __init__(self, npc, fid, kind, gt, now):
        self.npc, self.fid, self.kind = npc, fid, kind
        self.start_gt, self.seen = gt, now
        self.names = set()
        self.first_dir = {}        # who -> sector they were first seen in (from her)
        self.snaps = {}            # who -> snapshots seen
        self.close = {}            # who -> snapshots they were inside her keep distance (or rushing her)
        self.far_dmg = {}          # who -> damage dealt from beyond sniper range
        self.near_dmg = {}
        self.burned = {}
        self.in_car = {}
        self.last_dmg = {}         # who -> their dmg total at the last snapshot
        self.used = {}             # tactic -> times chosen
        self.pain = {}             # tactic -> damage she took while it was the plan
        self.last_hp = None
        self.cur_tactics = ()
        self.plan = None           # the last plan sent
        self.mem_told = set()
        self.weights = {}
        self.grp = "*"
        self.plans = 0
        self.ms = 0.0
        self.ms_max = 0.0
        self.summary_at = now
        self.modes = {}

    def note(self, v, prof):
        """Fold one snapshot into the fight's record (habits, pain of the last tactics)."""
        if self.last_hp is not None and v.hp < self.last_hp:
            for t in self.cur_tactics:
                self.pain[t] = self.pain.get(t, 0.0) + (self.last_hp - v.hp)
        self.last_hp = v.hp
        for p in v.players:
            n = p.n
            self.names.add(n)
            if n not in self.first_dir:
                self.first_dir[n] = sector(p.x - v.x, p.y - v.y)
            self.snaps[n] = self.snaps.get(n, 0) + 1
            if p.d <= prof["keep"] * 1.2:
                self.close[n] = self.close.get(n, 0) + 1
            new = p.dmg - self.last_dmg.get(n, 0.0)
            if new > 0:
                bucket = self.far_dmg if (p.d > prof["sniper_d"] and p.ranged) else self.near_dmg
                bucket[n] = bucket.get(n, 0.0) + new
            self.last_dmg[n] = max(self.last_dmg.get(n, 0.0), p.dmg)
            if p.br > 0:
                self.burned[n] = max(self.burned.get(n, 0), p.br)
            if p.car:
                self.in_car[n] = True

    def habits_of(self, n):
        """This fight's value of each habit for player n (None = no evidence either way)."""
        snaps = self.snaps.get(n, 0)
        if snaps == 0:
            return {}
        far, near = self.far_dmg.get(n, 0.0), self.near_dmg.get(n, 0.0)
        out = {"rusher": min(1.0, self.close.get(n, 0) / max(1.0, snaps * 0.5)),
               "burner": 1.0 if self.burned.get(n, 0) > 0 else 0.0,
               "car": 1.0 if self.in_car.get(n) else 0.0}
        if far + near > 0:
            out["sniper"] = far / (far + near)
        return out

    def live_mult(self, tactic):
        """Tactics that hurt her this fight: less of them for the rest of it (0.6..1.15)."""
        if not self.pain:
            return 1.0
        uses = max(1, self.used.get(tactic, 0))
        rate = self.pain.get(tactic, 0.0) / uses
        tot_uses = max(1, sum(self.used.values()))
        mean = sum(self.pain.values()) / tot_uses
        if mean <= 0.5:
            return 1.0
        return max(0.6, min(1.15, 1 - 0.3 * (rate - mean) / mean))


# ---------------------------------------------------------------------------------------------------------- planning
def ring_point(v, i, r):
    a = math.radians(i * 360.0 / DIRS)
    return v.x + math.cos(a) * r, v.y + math.sin(a) * r


def candidates(v):
    """Points she may walk to: the ring cells Lua says are open (all, when the snapshot had no ring), plus staying."""
    out = [{"x": v.x, "y": v.y, "i": -1, "r": 0, "seen": None}]
    ring_a = v.ring_a if v.ring_a is not None else [True] * DIRS
    for i in range(DIRS):
        a_open = ring_a[i]
        if a_open:
            x, y = ring_point(v, i, v.step)
            out.append({"x": x, "y": y, "i": i, "r": 1, "seen": v.seen_a[i] if v.seen_a is not None else None})
        b_open = v.ring_b[i] if v.ring_b is not None else True
        # an outer cell behind an obstacle is still hers when she can walk round it (a side cell is open): the spot
        # where a car meets the obstacle first
        if b_open and (a_open or ring_a[(i - 1) % DIRS] or ring_a[(i + 1) % DIRS]):
            x, y = ring_point(v, i, 2 * v.step)
            out.append({"x": x, "y": y, "i": i, "r": 2, "seen": v.seen_b[i] if v.seen_b is not None else None})
    return out


def closed_cells(v):
    """Ring cells that are NOT open (walls, fences, water, trees): obstacles a car meets on its way to her."""
    out = []
    for mask, r in ((v.ring_a, 1), (v.ring_b, 2)):
        if mask is None:
            continue
        for i in range(DIRS):
            if not mask[i]:
                out.append(ring_point(v, i, r * v.step))
    return out


def exits(v, c, nearest):
    """Ways on from candidate c that do not bring her closer to the nearest player (her way back is no exit)."""
    if c["i"] < 0:
        mask_a = v.ring_a if v.ring_a is not None else [True] * DIRS
        return sum(1 for j in range(DIRS) if mask_a[j]
                   and (nearest is None or dist(*ring_point(v, j, v.step), nearest.x, nearest.y) >= nearest.d))
    i, r = c["i"], c["r"]
    near_d = dist(c["x"], c["y"], nearest.x, nearest.y) if nearest is not None else 0
    n = 0
    outer = v.ring_b if v.ring_b is not None else [True] * DIRS
    ring_now = outer if r == 2 else (v.ring_a if v.ring_a is not None else [True] * DIRS)
    for di in (-2, -1, 1, 2):
        j = (i + di) % DIRS
        if ring_now[j]:
            px, py = ring_point(v, j, r * v.step)
            if nearest is None or dist(px, py, nearest.x, nearest.y) >= near_d - EXIT_SLACK:
                n += 1
    if r == 1 and outer[i]:
        px, py = ring_point(v, i, 2 * v.step)
        if nearest is None or dist(px, py, nearest.x, nearest.y) >= near_d:
            n += 1
    return n


class Planner:
    """The tactics. Pure: a View, the fight's record, the players' memories -> one plan dict (the call args)."""

    def __init__(self, prof):
        self.prof = prof

    # ---------------------------------------------------------------- whom first
    def priorities(self, v):
        """[(score, player, reason)] best first: burners near her bodies, stragglers, snipers, whoever hurt her."""
        c = v.centroid()
        out = []
        for p in v.players:
            s, why = 0.0, "near"
            mem = p.habit
            burner = p.br > 0 or mem.get("burner", 0) >= HABIT_ON
            if burner:
                near_body = any(dist(p.x, p.y, b[0], b[1]) <= 6 for b in v.corpse_pts)
                s, why = s + 40 + (20 if near_body else 0), "burner"
            alone = (p.fr == 0) if p.fr >= 0 else (c is not None and len(v.players) > 1
                                                   and dist(p.x, p.y, c[0], c[1]) > 12)
            if alone and len(v.players) > 1:
                s += 30
                why = why if s > 60 else "straggler"
            sniper = p.ranged and p.d > self.prof["sniper_d"] and (p.rd > 0 or p.dmg > 0
                                                                   or mem.get("sniper", 0) >= HABIT_ON)
            if sniper:
                s += 25
                why = why if why == "burner" else "sniper"
            if p.rd > 0:
                s += min(30.0, p.rd * 2)
                if why == "near":
                    why = "revenge"
            if p.rl or p.hp < 40 or (p.ranged and p.am + p.ac <= 6):
                s += 10
                if why == "near":
                    why = "weak"
            s -= p.d * 0.3
            if p.car:
                s -= 20                 # a wave can't catch a car
            out.append((s, p, why))
        out.sort(key=lambda t: -t[0])
        return out

    # ---------------------------------------------------------------- her stance
    def stance(self, v, f, threats, hidden_ok, w):
        """(mode, utilities) for this snapshot. w = tactic -> weight (learned x this fight)."""
        prof = self.prof
        u = {m: 0.0 for m in MODES}
        if not v.players:
            u["hold" if v.corpses > 0 else "free"] = 1.0
            return max(u, key=lambda m: u[m]), u
        nearest = v.players[0]
        rushers = [p for p in v.players if p.habit.get("rusher", 0) >= HABIT_ON or p.d < prof["keep"] * 1.5]
        snipers = [p for p in v.players if p.ranged and (p.d > prof["sniper_d"] or p.habit.get("sniper", 0) >= HABIT_ON)]
        u["kite"] = 0.6
        # a car closes fast: it counts as nearer than it is (km/h * 0.5 = tiles it covers in about 2 s)
        near_eff = min(p.d - (p.spd * 0.5 if p.car else 0) for p in v.players)
        if near_eff > prof["far"]:
            u["hold"] = 0.8
        if v.curse is not None and v.pct < prof["low"]:
            dc = dist(v.x, v.y, v.curse[0], v.curse[1])
            u["fallback"] = 0.9 if dc > v.curse[2] * 0.5 else 0.3
        if v.horde >= 5 and rushers and v.horde_c is not None:
            u["lure"] = 0.75 + 0.05 * min(4, len(rushers))
        if snipers and hidden_ok:
            u["hide"] = (0.7 + 0.1 * min(3, len(snipers))) * prof["hide_bias"]
        if threats >= 3 and hidden_ok:
            u["hide"] = max(u["hide"], 0.65)
        for m in MODES:
            u[m] *= w.get("mode:" + m, 1.0)
        return max(u, key=lambda m: (u[m], -MODES.index(m))), u

    # ---------------------------------------------------------------- where
    def score_point(self, v, c, mode, ctx):
        prof = self.prof
        players, nearest = v.players, ctx["nearest"]
        sc = 0.0
        if players:
            dn = min(dist(c["x"], c["y"], p.x, p.y) / (1 + ctx["danger"][p.n] / 50) for p in players)
            sc += 3 * min(dn, 30)
            sc += 0.5 * sum(min(dist(c["x"], c["y"], p.x, p.y), 60) for p in players) / len(players)
            if c["i"] >= 0 and ctx["away"] is not None:
                ax, ay = ctx["away"]
                cx, cy = c["x"] - v.x, c["y"] - v.y
                L = math.hypot(cx, cy)
                if L > 0.1:
                    sc += 6 * (cx * ax + cy * ay) / L
            if dn < prof["keep"] * 0.6:
                sc -= 40
        ex = exits(v, c, nearest)
        c["exits"] = ex
        sc += -1000 if ex < 2 else 2 * min(ex, 5)
        if c["seen"] is False:
            sc += 8 + (10 if ctx["snipers"] else 0) + (10 if mode == "hide" else 0)
        elif c["seen"] is True and mode == "hide":
            sc -= 15
        for fx, fy in v.fires:
            if dist(c["x"], c["y"], fx, fy) < 2.5:
                sc -= 80
        if v.corpse_pts:
            bx = sum(b[0] for b in v.corpse_pts) / len(v.corpse_pts)
            by = sum(b[1] for b in v.corpse_pts) / len(v.corpse_pts)
            over = dist(c["x"], c["y"], bx, by) - prof["leash"] * 0.8
            if over > 0:
                sc -= 2 * over             # her bodies only rise near her
        if v.curse is not None:
            dc = dist(c["x"], c["y"], v.curse[0], v.curse[1])
            if mode == "fallback":
                sc -= 1.5 * dc
                if dc <= v.curse[2]:
                    sc += 10
        if mode == "lure" and v.horde_c is not None and ctx["centre"] is not None and c["i"] >= 0:
            gx, gy = ctx["centre"]
            sd, t = seg_dist(gx, gy, c["x"], c["y"], v.horde_c[0], v.horde_c[1])
            if 0.15 < t < 0.9:
                sc += 15 * (1 - min(sd, 6) / 6)
        if mode == "hold" and c["i"] < 0:
            sc += 25
        if ctx["sides"] and c["i"] >= 0:
            s = sector(c["x"] - v.x, c["y"] - v.y)
            sc -= 6 * ctx["sides"][s]          # the sides they usually come from: more of them on the way
        if ctx["cars"] and c["i"] >= 0:
            for car in ctx["cars"]:
                if any(seg_dist(car.x, car.y, c["x"], c["y"], ox, oy)[0] < 1.6 for ox, oy in ctx["closed"]):
                    sc += 12               # an obstacle between the car and her: the car meets it first
                    c["bait"] = True
                    break
        prev = ctx["prev"]
        if prev is not None and dist(c["x"], c["y"], prev[0], prev[1]) < 2.0:
            sc += 5                        # steady: no jitter between two near-equal points
        return sc

    # ---------------------------------------------------------------- what now
    def action(self, v, f, mode, best, prio, w):
        """(act, utility, wave or None): at most one, and only one the mod allows now (v.ok)."""
        ok = v.ok
        u = {}
        players = v.players
        cornered = best is None or best.get("exits", 0) < 2
        close = [p for p in players if p.d <= 3]
        cars = [p for p in players if p.car and p.spd > 15 and p.d < 8]
        if ok["fade"] and players and (cornered or len(close) >= 2 or cars):
            u["fade"] = 1.0
        if ok["sing"] and v.corpses >= 3 and players:
            busy = sum(1 for p in players if p.busy()) / len(players)
            s = 0.3 + 0.7 * busy + (0.2 if v.spread() > 12 else 0)
            if all(p.d > 12 for p in players):
                s += 0.3
            # a gun near her that is free to shoot breaks the song
            if any(p.ranged and p.d <= 10 and not p.busy() for p in players):
                s -= 0.5
            u["sing"] = s
        if ok["call"] and players and v.horde < 6:
            hurt = sum(p.rd for p in players)
            u["call"] = 0.55 + (0.2 if hurt > 10 else 0) + (0.1 if mode == "lure" else 0)
        wave = None
        if ok["wave"] and v.horde >= 3:
            for s, p, why in prio:
                if p.car:
                    continue
                kind = "push"
                if why == "sniper":
                    kind = "rush"
                elif p.ranged and p.am + p.ac > 40:
                    kind = "drain"
                elif why == "revenge":
                    kind = "revenge"
                n = int(max(2, min(12, math.ceil(v.horde * (0.6 if why in ("burner", "straggler") else 0.4)))))
                wave = {"to": p.n, "n": n, "kind": kind, "why": why}
                u["wave"] = 0.5 + min(0.45, max(0.0, s) / 120)
                break
        if ok["ritual"] and (not players or players[0].d > 20) and v.pct > 0.3:
            u["ritual"] = 0.7
        for a in list(u):
            u[a] *= w.get("act:" + a, 1.0)
        if not u:
            return None, 0.0, None
        a = max(u, key=lambda k: (u[k], -ACTS.index(k)))
        if a == "fade":
            return a, u[a], None
        if u[a] < 0.5:
            return None, u[a], None
        return a, u[a], (wave if a == "wave" else None)

    # ---------------------------------------------------------------- the whole plan
    def plan(self, v, f, sides, prev):
        prof = self.prof
        w = {}
        for t in set(list(f.weights) + ["mode:" + m for m in MODES] + ["act:" + a for a in ACTS]):
            w[t] = f.weights.get(t, 1.0) * f.live_mult(t)
        danger = {}
        for p in v.players:
            d = 10 + (20 if p.ranged else 0) + (10 if p.wp in ("fire", "blast") else 0) + min(30, p.rd * 2)
            d += 15 * p.habit.get("sniper", 0) + 10 * p.habit.get("rusher", 0)
            danger[p.n] = d
        centre = v.centroid()
        away = None
        if centre is not None:
            ax, ay = v.x - centre[0], v.y - centre[1]
            L = math.hypot(ax, ay)
            away = (ax / L, ay / L) if L > 0.1 else None
        snipers = [p for p in v.players if p.ranged and (p.d > prof["sniper_d"] or p.habit.get("sniper", 0) >= HABIT_ON)]
        cars = [p for p in v.players if p.car or p.habit.get("car", 0) >= HABIT_ON and p.d < 40]
        cands = candidates(v)
        hidden_ok = any(c["seen"] is False for c in cands)
        threats = sum(1 for p in v.players if p.d < prof["keep"] * 2)
        mode, _ = self.stance(v, f, threats, hidden_ok, w)
        ctx = {"nearest": v.players[0] if v.players else None, "danger": danger, "centre": centre, "away": away,
               "snipers": bool(snipers), "cars": [p for p in v.players if p.car], "closed": closed_cells(v),
               "sides": sides, "prev": prev}
        best, best_s = None, None
        for c in cands:
            s = self.score_point(v, c, mode, ctx)
            if best_s is None or s > best_s:
                best, best_s = c, s
        prio = self.priorities(v)
        act, _, wave = self.action(v, f, mode, best, prio, w)
        out = {"v": PLAN_V, "fid": v.fid, "mode": mode}
        why = mode
        if mode != "free" and best is not None and best["i"] >= 0:
            out["x"], out["y"], out["z"] = round(best["x"], 1), round(best["y"], 1), int(v.z)
        nearest = v.players[0] if v.players else None
        run = nearest is not None and (nearest.d < prof["keep"] or any(p.car and p.d < 40 for p in v.players))
        if run:
            out["run"] = True
        hints = []
        if mode != "free" and nearest is not None and nearest.d < 15 and (v.inb or v.doors):
            hints.append("closeDoors")
        if mode == "hide" or snipers:
            hints.append("breakSight")
        if cars or (best is not None and best.get("bait")):
            hints.append("carProof")
        if act == "fade":
            far = self.fade_point(v, cands, ctx)
            if far is not None:
                out["x"], out["y"], out["z"] = round(far[0], 1), round(far[1], 1), int(v.z)
            hints.append("teleport")
        if hints:
            out["hints"] = hints
        if act is not None:
            out["act"] = act
            why = act
        if wave is not None:
            out["wave"] = wave
            why = "wave_" + wave["why"]
        if act in ("call",) or mode == "lure":
            hp_ = self.horde_point(v, centre)
            if hp_ is not None:
                out["horde"] = {"x": round(hp_[0], 1), "y": round(hp_[1], 1)}
        if prio:
            out["focus"] = [p.n for s, p, r in prio[:3]]
        if mode == "lure":
            why = "lure"
        elif mode == "hide" and snipers:
            why = "hide_sniper"
        elif mode == "fallback":
            why = "fallback_curse"
        elif act == "sing":
            why = "sing_busy"
        elif act == "fade" and (best is None or best.get("exits", 0) < 2):
            why = "fade_cornered"
        elif act is None and best is not None and best.get("bait"):
            why = "car_bait"
        out["why"] = why
        # a short plan while players are close, a longer one while nothing is happening
        ttl = TTL_MIN + (TTL_MAX - TTL_MIN) * (min(nearest.d, 30) / 30 if nearest is not None else 1)
        out["ttl"] = int(max(TTL_MIN, min(TTL_MAX, round(ttl))))
        tactics = ("mode:" + mode,) + (("act:" + act,) if act else ())
        return out, tactics

    def fade_point(self, v, cands, ctx):
        """Where a mist-fade should take her: the open point farthest from everyone, with ways on."""
        best, bs = None, None
        for c in cands:
            if c["i"] < 0 or c["r"] != 2:
                continue
            dn = min((dist(c["x"], c["y"], p.x, p.y) for p in v.players), default=0)
            s = dn + 3 * min(5, c.get("exits", exits(v, c, ctx["nearest"])))
            if bs is None or s > bs:
                best, bs = (c["x"], c["y"]), s
        return best

    def horde_point(self, v, centre):
        """Where her called horde should stand: between her and the group, a few tiles out (the mod rings it)."""
        if centre is None:
            return None
        dx, dy = centre[0] - v.x, centre[1] - v.y
        L = math.hypot(dx, dy)
        if L < 0.5:
            return None
        r = min(L * 0.5, 7.0)
        return v.x + dx / L * r, v.y + dy / L * r


# ---------------------------------------------------------------------------------------------------------- the engine
class BossBrain:
    """The engine's boss tactics: `boss` / `bossEnd` lines in, plans out (bridge call fn "boss")."""

    def __init__(self, db=None, clock=time.monotonic):
        self.mem = BossMemory(db)
        self.clock = clock
        self.fights = {}           # npc (the boss's memory key) -> Fight
        self.waiting = {}          # npc -> (msg, View) newest snapshot not yet planned
        self.stats = {"snaps": 0, "plans": 0, "ends": 0, "over_budget": 0, "bad": 0, "learned": 0}

    # ---------------------------------------------------------------- lines from Lua
    def on_snap(self, npc, msg):
        d = msg.get("d")
        if not isinstance(d, dict):
            self.stats["bad"] += 1
            return
        self.stats["snaps"] += 1
        if npc not in self.waiting and npc not in self.fights and len(self.fights) >= MAX_BOSSES:
            self.stats["bad"] += 1
            return
        self.waiting[npc] = msg            # only the newest is planned (older ones are stale by then)

    def on_end(self, npc, msg, gt):
        f = self.fights.pop(npc, None)
        self.waiting.pop(npc, None)
        if f is None or (msg.get("fid") is not None and msg.get("fid") != f.fid):
            return None
        self.stats["ends"] += 1
        return self.finish(f, msg.get("how") if msg.get("how") in ENDS else "lost", gt)

    def finish(self, f, how, gt):
        """Habits into the memory file; tactic weights learn from how it ended."""
        outcome = ENDS.get(how, 0)
        for n in f.names:
            dirs = [0] * 8
            if n in f.first_dir:
                dirs[f.first_dir[n]] = 1
            dmg = f.far_dmg.get(n, 0.0) + f.near_dmg.get(n, 0.0)
            self.mem.save_player(f.kind, n, f.habits_of(n), dirs, dmg, outcome < 0, gt)
        pains = {}
        if f.used:
            mean = sum(f.pain.values()) / max(1, sum(f.used.values()))
            for t, k in f.used.items():
                pains[t] = f.pain.get(t, 0.0) / k - mean
        self.mem.learn(f.kind, f.grp, f.used, outcome, pains, gt)
        self.mem.commit()
        if outcome != 0:
            self.stats["learned"] += 1
        log.info("boss %s fight %s ended (%s) after %d plans: %d players, tactics %s", f.npc, f.fid, how, f.plans,
                 len(f.names), ",".join("%s=%d" % kv for kv in sorted(f.used.items())) or "-")
        return how

    # ---------------------------------------------------------------- planning
    def tick(self, gt):
        """Plan every boss with a new snapshot, within BUDGET_MS. Returns [(npc, plan args)]."""
        out = []
        now = self.clock()
        t0 = time.perf_counter()
        for npc in sorted(self.waiting):
            if out and (time.perf_counter() - t0) * 1000 > BUDGET_MS:
                self.stats["over_budget"] += 1
                break                          # the rest next loop turn
            msg = self.waiting.pop(npc)
            t1 = time.perf_counter()
            plan = self.plan_one(npc, msg, gt, now)
            ms = (time.perf_counter() - t1) * 1000
            f = self.fights.get(npc)
            if f is not None:
                f.ms += ms
                f.ms_max = max(f.ms_max, ms)
                self.summary(f, now)
            if plan is not None:
                out.append((npc, plan))
        for npc in [n for n, f in self.fights.items() if now - f.seen > STALE_S]:
            self.finish(self.fights.pop(npc), "lost", gt)
        return out

    def plan_one(self, npc, msg, gt, now):
        v = View(msg["d"])
        f = self.fights.get(npc)
        if f is None or f.fid != v.fid:
            if f is not None:
                self.finish(f, "lost", gt)       # a new fight without an end line for the old one
            f = Fight(npc, v.fid, v.kind, gt, now)
            self.fights[npc] = f
        f.seen = now
        for p in v.players:
            p.habit = self.mem.player(f.kind, p.n)
        names = f.names | {p.n for p in v.players}
        if group_key(names) != f.grp:
            f.grp = group_key(names)
            f.weights = self.mem.weights(f.kind, f.grp)
        f.note(v, v.prof)
        sides = self.sides(v)
        prev = (f.plan["x"], f.plan["y"]) if f.plan is not None and "x" in f.plan else None
        plan, tactics = Planner(v.prof).plan(v, f, sides, prev)
        if protocol_ask(msg) is not None:
            plan["ask"] = protocol_ask(msg)
        mem = self.memory_lines(f, v)
        if mem:
            plan["mem"] = mem
        for t in tactics:
            f.used[t] = f.used.get(t, 0) + 1
        f.cur_tactics = tactics
        f.plans += 1
        f.modes[plan["mode"]] = f.modes.get(plan["mode"], 0) + 1
        self.stats["plans"] += 1
        old = f.plan
        f.plan = plan
        if old is None or old.get("mode") != plan.get("mode") or old.get("act") != plan.get("act") \
                or (plan.get("wave") or {}).get("to") != (old.get("wave") or {}).get("to"):
            log.info("boss %s #%d %s%s%s why=%s hp=%d%% p=%d", npc, f.plans, plan["mode"],
                     ("->%d,%d" % (plan["x"], plan["y"])) if "x" in plan else "",
                     (" " + plan["act"] + ("@" + plan["wave"]["to"] if "wave" in plan else "")) if "act" in plan else "",
                     plan["why"], int(v.pct * 100), len(v.players))
        return plan

    def sides(self, v):
        """sector -> 0..1: how often the players near her now first came at her from that side (memory)."""
        tot = [0.0] * 8
        for p in v.players:
            dirs = p.habit.get("dirs") or []
            s = sum(dirs)
            if s >= 3:
                for i, c in enumerate(dirs[:8]):
                    tot[i] += c / s
        m = max(tot)
        if m <= 0:
            return None
        return [t / m for t in tot]

    def memory_lines(self, f, v):
        """Short lines for the NPC System's boss memory ring (zns.remember on her key): what she has learned about
        a player, once per fight per player. "who|text"."""
        out = []
        for p in v.players:
            if p.n in f.mem_told or len(out) >= 3:
                continue
            h = p.habit
            if h.get("fights", 0) < 1:
                continue
            words = []
            if h.get("sniper", 0) >= HABIT_ON:
                words.append("shoots from afar")
            if h.get("rusher", 0) >= HABIT_ON:
                words.append("rushes in")
            if h.get("burner", 0) >= HABIT_ON:
                words.append("burns my dead")
            if h.get("car", 0) >= HABIT_ON:
                words.append("comes in a car")
            f.mem_told.add(p.n)
            if words:
                out.append(("%s|%s" % (p.n, ", ".join(words)))[:120])
        return out

    def summary(self, f, now):
        if now - f.summary_at < SUMMARY_S:
            return
        f.summary_at = now
        log.info("boss %s fight %s: %d plans, %.2f ms avg, %.2f ms max, modes %s", f.npc, f.fid, f.plans,
                 f.ms / max(1, f.plans), f.ms_max, ",".join("%s=%d" % kv for kv in sorted(f.modes.items())))


def protocol_ask(msg):
    a = msg.get("ask")
    if isinstance(a, int) and not isinstance(a, bool) and a >= 1:
        return a
    return None
