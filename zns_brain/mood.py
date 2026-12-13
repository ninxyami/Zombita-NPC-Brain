"""Moodlets and emotions: the read side of ZNS_Mood.lua, for the Python brain.

Lua owns the moodlets (it adds, renews and ends them, and stores rec.emo / rec.emoLv). Python reads the snapshot's
rec.moodlets to work out the same dominant emotion when it projects a record forward, and to know why an NPC feels
the way it does. The words (labels, reasons) stay in ZNS_MoodData.lua; the snapshot carries them ready-made as
rec.feel ("Very sad: lost Tom") and rec.why (the top three reasons).
"""

import math

from .schema import _or

# ZNS_MoodData.EMOTIONS order (the tie-break: first wins) and MD.LEVELS
EMOTIONS = ["grieving", "scared", "angry", "sad", "tense", "uncomfortable", "happy", "flirty", "confident",
            "playful", "inspired", "bored"]
LEVELS = [8, 20, 40]


def _moodlets(rec):
    lst = rec.get("moodlets")
    return lst if isinstance(lst, list) else []


def points(rec, raw=False):
    """Emotion -> points: every moodlet feeding it, good or bad, counts (the Sims 4 rule)."""
    out = {}
    for m in _moodlets(rec):
        if not isinstance(m, dict) or m.get("e") is None:
            continue
        p = m.get("p")
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            # L6: a heavy one (m.hv) counts x HEAVY_W while it weighs
            w = HEAVY_W if (m.get("hv") is not None and not raw) else 1
            out[m["e"]] = out.get(m["e"], 0) + abs(p * _or(m.get("n"), 1)) * w
    return out


def dominant(rec):
    """Mo.dominant: (emotion, strength 1..3, points), or (None, 0, points) when nothing is strong enough."""
    pts = points(rec)
    best, bp = None, 0
    for e in EMOTIONS:
        v = pts.get(e, 0)
        if v > bp:
            best, bp = e, v
    if best is not None and any(isinstance(m, dict) and m.get("hv") is not None for m in _moodlets(rec)):
        bp = points(rec, raw=True).get(best, bp)   # L6: strength from the real points
    if best is None or bp < LEVELS[0]:
        return None, 0, bp
    lv = 3 if bp >= LEVELS[2] else (2 if bp >= LEVELS[1] else 1)
    return best, lv, bp


def expire(rec, h, weight=True):
    """Drop moodlets whose time is up (Mo.tick's first step), end heavy hours that are over (L6: the moodlet's start
    moves to the end of them) and refresh rec.emo / rec.emoLv / rec.emo2. weight = the emoWeight sandbox option."""
    lst = rec.get("moodlets")
    if isinstance(lst, list):
        rec["moodlets"] = [m for m in lst if isinstance(m, dict) and isinstance(m.get("u"), (int, float))
                           and m["u"] > h]
        for m in rec["moodlets"]:
            hv = m.get("hv")
            if hv is not None and (not weight or not _num(hv) or hv <= h):
                if _num(hv) and hv <= h and hv > _or(m.get("s"), 0):
                    m["s"] = hv
                m.pop("hv", None)
        if not rec["moodlets"]:
            rec["moodlets"] = None
    e, lv, _ = dominant(rec)
    rec["emo"] = e
    rec["emoLv"] = lv if e is not None else None
    rec["emo2"] = second(rec, e)[0] if (e is not None and weight) else None


# ----------------------------------------------------------------- L6 (12-12): emotions with weight
# The same numbers as ZNS_MoodData.lua; python/tests/test_mood_weight.py checks every table against the Lua (lupa).
# Lua owns the state (it adds the moodlets, sets m.hv, vents, tells dreams); Python reads it to plan with the same
# answers: mixed feelings, what blocks leisure, mood x learning and work, the fight tilt.

HEAVY = {"petDied": 12, "grief": 18, "sawTurn": 8, "nearDeath": 6, "bitten": 12, "betrayed": 10, "sawDeath": 6,
         "brokeUp": 8, "abandoned": 6}
HEAVY_MAX_H = 24
HEAVY_GOOD_MAX = 4
HEAVY_W = 2
VALENCE = {"grieving": -1, "scared": -1, "angry": -1, "sad": -1, "tense": -1, "uncomfortable": -1, "bored": -1,
           "happy": 1, "flirty": 1, "confident": 1, "playful": 1, "inspired": 1}
LV_K = [0.5, 1, 1.5]
DRIVES = {
    "angry": {"fill": {"CHORE": 0.35, "GUARD": 0.15, "exercise": 0.35}, "id": "workedOff"},
    "scared": {"fill": {"GUARD": 0.25, "GO_HOME": 0.2, "HIDE": 0.2}, "id": "settledDown"},
    "tense": {"fill": {"GUARD": 0.25, "CHORE": 0.2, "WASH": 0.15, "stretch": 0.2}, "id": "settledDown"},
    "sad": {"fill": {"VISIT": 0.3, "HOBBY": 0.15, "sunset": 0.2, "stars": 0.2}, "id": "littleBetter"},
    "bored": {"fill": {"HOBBY": 0.4, "VISIT": 0.3, "LOOT": 0.2, "exercise": 0.2, "dance": 0.2}, "id": "busyAgain"},
    "uncomfortable": {"fill": {"WASH": 0.4, "SLEEP": 0.3, "warm": 0.3}, "id": "littleBetter"},
}
DRIVE_LEAN = {
    "angry": {"CHORE:boarding": 0.12, "HOBBY:tinkering": 0.1, "HOBBY:guitar": -0.05},
    "scared": {"CHORE:boarding": 0.15, "CHORE:curtains": 0.12, "HOBBY:window": 0.1, "HOBBY:radio": 0.05},
    "tense": {"CHORE:cleaning": 0.1, "HOBBY:window": 0.08},
    "sad": {"HOBBY:diary": 0.12, "HOBBY:radio": 0.08, "HOBBY:guitar": 0.05},
    "grieving": {"HOBBY:diary": 0.12, "CHORE:plot": 0.08},
    "bored": {"HOBBY:tinkering": 0.1, "HOBBY:fishing": 0.08, "HOBBY:radio": 0.05},
    "inspired": {"HOBBY:guitar": 0.12, "HOBBY:diary": 0.1, "HOBBY:tinkering": 0.08},
    "playful": {"HOBBY:guitar": 0.12, "HOBBY:coffee": 0.08},
    "happy": {"HOBBY:coffee": 0.08, "HOBBY:gardening": 0.08},
    "uncomfortable": {"CHORE:cleaning": 0.08},
    "confident": {"CHORE:rain": 0.06, "HOBBY:tinkering": 0.06},
    "flirty": {"HOBBY:guitar": 0.08},
}
BLOCKS = {"uncomfortable": 2, "scared": 2, "grieving": 3}
BLOCK_HOBBY = -0.5
LEARN = {"inspired": 1.2, "confident": 1.1, "playful": 1.05, "happy": 1.05, "flirty": 1.0, "bored": 0.95,
         "angry": 0.95, "tense": 0.9, "uncomfortable": 0.9, "scared": 0.9, "sad": 0.85, "grieving": 0.8}
WORK = {"confident": 1.15, "inspired": 1.1, "happy": 1.1, "playful": 1.05, "flirty": 1.0, "bored": 0.95, "angry": 0.95,
        "tense": 0.95, "uncomfortable": 0.9, "scared": 0.9, "sad": 0.85, "grieving": 0.8}
WORK_SAFE = {"watch", "patch"}
MULT_MIN, MULT_MAX = 0.8, 1.2
TYPE_BIAS = {
    "grump": {"angry": 1.4, "annoyed": 1.4, "playful": 0.8, "happy": 0.9},
    "coward": {"scared": 1.4, "tense": 1.2, "confident": 0.8},
    "social": {"lonely": 1.4, "missesYou": 1.3, "happy": 1.1, "playful": 1.1},
    "loner": {"lonely": 0.6, "missesYou": 0.7, "annoyed": 1.2},
    "fighter": {"scared": 0.7, "confident": 1.2, "bored": 1.2},
    "protector": {"scared": 0.85, "angry": 1.1, "grateful": 1.1},
    "medic": {"sad": 1.15, "grateful": 1.2, "sawDeath": 1.1},
    "hoarder": {"tense": 1.2, "sharedFood": 0.8, "angry": 1.1},
    "reckless": {"scared": 0.75, "playful": 1.2, "bored": 1.3},
    "quiet": {"playful": 0.8, "insulted": 1.2},
    "reserved": {"flirty": 0.8, "insulted": 1.2, "goodTalk": 0.8},
    "scavenger": {"inspired": 1.15, "bored": 1.2},
    "survivor": {"tense": 1.1},
}
BIAS_MIN, BIAS_MAX = 0.6, 1.4
FIGHT = {
    "angry": {"dmg": 1.12, "guard": 0.8, "courage": 10, "take": 1},
    "scared": {"speed": 1.08, "guard": 1.05, "courage": -10},
    "confident": {"hit": 1.06, "courage": 5},
    "tense": {"guard": 1.08},
    "grieving": {"courage": 5},
}
FIGHT_FLOOR = 1
FIGHT_GUARD_MIN = 0.7
GRIEF_ADD_MAX = 0.1
DREAM_LOST = {"grief", "petDied", "sawDeath", "sawTurn", "brokeUp"}
DREAM_FEAR = {"nearDeath", "bitten", "fright", "unsafe", "abandoned"}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _r1(v):
    """Lua's r1: math.floor(v * 10 + 0.5) / 10."""
    return math.floor(v * 10 + 0.5) / 10


def lv_k(lv):
    return LV_K[int(_clamp(int(lv or 1), 1, 3)) - 1]


def second(rec, e, pts=None):
    """Mo.second: the strongest emotion of the other kind than e with at least LEVELS[0] points, and its strength."""
    if e is None:
        return None, 0
    pts = points(rec) if pts is None else pts
    val = VALENCE.get(e, 0)
    best, bp = None, 0
    for x in EMOTIONS:
        v = pts.get(x, 0)
        if x != e and VALENCE.get(x, 0) != val and v > bp:
            best, bp = x, v
    if best is None or bp < LEVELS[0]:
        return None, 0
    bp = points(rec, raw=True).get(best, bp)
    return best, (3 if bp >= LEVELS[2] else (2 if bp >= LEVELS[1] else 1))


def bias(ptype, mid, emo, cast=None):
    """Mo.bias: x a new moodlet's points for this personality type; cast = a cast row (cast_of) wins for its keys."""
    cb = cast.get("bias") if cast else None
    if cb:
        k = cb.get(mid or "")
        if k is None:
            k = cb.get(emo or "")
        if k is not None:
            return _clamp(k, BIAS_MIN, BIAS_MAX)
    t = TYPE_BIAS.get(ptype or "")
    if t is None:
        return 1
    k = t.get(mid or "")
    if k is None:
        k = t.get(emo or "")
    if k is None:
        return 1
    return _clamp(k, BIAS_MIN, BIAS_MAX)


def heavy_h(mid, heavy=None):
    """Mo.heavyH: game hours moodlet mid weighs (None = not heavy); heavy = a registered def's own heavy field."""
    hv = heavy if heavy is not None else HEAVY.get(mid or "")
    if not _num(hv) or hv <= 0:
        return None
    return min(hv, HEAVY_MAX_H)


def blocks(rec, weight=True):
    """Mo.blocks(rec, "leisure"): no hobbies or small leisure acts while very scared or miserable."""
    e = rec.get("emo")
    if e is None or not weight:
        return False
    at = BLOCKS.get(e)
    return at is not None and _or(rec.get("emoLv"), 1) >= at


def drives(rec, weight=True):
    """Mo.drives: the planner leanings L6 adds ({"HOBBY": BLOCK_HOBBY} while leisure is blocked, else None)."""
    return {"HOBBY": BLOCK_HOBBY} if blocks(rec, weight) else None


def _mood_mult(rec, tbl, weight):
    e = rec.get("emo")
    if e is None or not weight:
        return 1
    v = tbl.get(e)
    if v is None:
        return 1
    return _clamp(_r1((1 + (v - 1) * lv_k(rec.get("emoLv"))) * 100) / 100, MULT_MIN, MULT_MAX)


def learn_mult(rec, weight=True):
    """Mo.learnMult: x on what doing something teaches."""
    return _mood_mult(rec, LEARN, weight)


def work_mult(rec, kind=None, weight=True):
    """Mo.workMult: x on how often a role's work comes round; never the safety kinds."""
    if kind in WORK_SAFE:
        return 1
    return _mood_mult(rec, WORK, weight)


def fight_tilt(rec, on=False, grief=None):
    """Mo.fightTilt: trade-offs with floors (dmg, hit, speed never under FIGHT_FLOOR). on = emoFight (or the live flag).
    grief = lane L4's angry-grief adds {hit, dmg} (each kept in 0..GRIEF_ADD_MAX), or None."""
    out = {"on": False, "dmg": 1, "hit": 1, "speed": 1, "guard": 1, "courage": 0, "take": 0}
    if not on:
        return out
    out["on"] = True
    if isinstance(grief, dict):
        for k in ("hit", "dmg"):
            v = grief.get(k)
            if _num(v):
                out[k] = out[k] + _clamp(v, 0, GRIEF_ADD_MAX)
    e = rec.get("emo")
    f = FIGHT.get(e) if e is not None else None
    if f is None:
        return out
    k = lv_k(rec.get("emoLv"))
    out["emo"], out["lv"] = e, _or(rec.get("emoLv"), 1)

    def mult(v):
        return _r1((1 + ((1 if v is None else v) - 1) * k) * 100) / 100

    out["dmg"] = max(FIGHT_FLOOR, mult(f.get("dmg")) + (out["dmg"] - 1))
    out["hit"] = max(FIGHT_FLOOR, mult(f.get("hit")) + (out["hit"] - 1))
    out["speed"] = max(FIGHT_FLOOR, mult(f.get("speed")))
    out["guard"] = max(FIGHT_GUARD_MIN, mult(f.get("guard")))
    out["courage"] = math.floor(f.get("courage", 0) * k + 0.5)
    out["take"] = math.floor(f.get("take", 0) * k + 0.5)
    return out


def dream_kind(rec, day=0):
    """Mo.dreamKind: (kind, who) of last night's dream. A cast member on a quiet night dreams of its bio: the one it
    lost on even game days, its dread on odd ones."""
    kind, who = dream_from(rec)
    if kind != "odd":
        return kind, who
    c = cast_of(rec)
    if c is None:
        return kind, who
    if c.get("lost") is not None and (day % 2 == 0 or c.get("dread") is None):
        return "lost", c["lost"]
    if c.get("dread") in DREAD:
        return "dread", DREAD[c["dread"]]
    return kind, who


def dream_from(rec):
    """Mo.dreamFrom: (kind, who) from the moodlets it carries (never sleep data)."""
    lost, lw, fear = None, 0, False
    for m in _moodlets(rec):
        if not isinstance(m, dict):
            continue
        w = abs(_or(m.get("p"), 0) * _or(m.get("n"), 1))
        if m.get("id") in DREAM_LOST and m.get("w") is not None and w > lw:
            lost, lw = m, w
        if m.get("id") in DREAM_FEAR:
            fear = True
    if lost is not None:
        return "lost", lost.get("w")
    if fear:
        return "fear", None
    e = rec.get("emo")
    if e is not None and VALENCE.get(e, 0) > 0:
        return "good", None
    return "odd", None

# the 30-person cast (ZNS_MoodCastData.lua, keyed by rec.roster.c): who it lost, its dread, its own bias
DREAD = {'alone': 'all alone, everyone gone', 'leaveHome': 'a long way from home, and lost', 'shutIn': 'shut in a room with no door', 'dark': 'in the dark, and something was moving', 'bitten': 'bitten, and nobody would come near me'}
CAST = {
    "c01": {'lost': 'Dale', 'dread': 'alone', 'bias': {'bitten': 1.3, 'sawTurn': 1.2}},
    "c02": {'dread': 'leaveHome', 'bias': {'betrayed': 1.3, 'hurt': 1.2}},
    "c03": {'lost': 'my brother', 'dread': 'shutIn', 'bias': {'angry': 1.2}},
    "c04": {'lost': 'my partner', 'bias': {'betrayed': 1.3, 'sharedFood': 0.7}},
    "c05": {'lost': 'Arthur', 'dread': 'dark'},
    "c06": {'dread': 'alone', 'bias': {'scared': 1.1, 'playful': 1.2}},
    "c07": {'lost': 'Lily', 'dread': 'alone', 'bias': {'lonely': 1.3, 'grateful': 1.2}},
    "c08": {'lost': 'Danny Reyes', 'bias': {'sawTurn': 1.3, 'sawDeath': 1.2}},
    "c09": {'bias': {'annoyed': 1.3, 'lonely': 0.7}},
    "c10": {'dread': 'shutIn', 'bias': {'inspired': 1.2}},
    "c11": {'dread': 'dark'},
    "c12": {'dread': 'leaveHome', 'bias': {'sharedFood': 0.7, 'tense': 1.2}},
    "c13": {'lost': 'Mom and Dad', 'dread': 'bitten'},
    "c14": {'lost': 'the dogs at the shelter', 'bias': {'petDied': 1.3, 'lonely': 0.7}},
    "c15": {'dread': 'shutIn', 'bias': {'starving': 1.4}},
    "c16": {'lost': 'Lily', 'bias': {'worried': 1.3}},
    "c17": {'dread': 'alone', 'bias': {'insulted': 1.2}},
    "c18": {'dread': 'shutIn', 'bias': {'insulted': 1.3, 'grateful': 1.2}},
    "c19": {'dread': 'dark', 'bias': {'inspired': 1.1}},
    "c20": {'lost': 'Daniel', 'dread': 'alone'},
    "c21": {'dread': 'dark', 'bias': {'goodTalk': 1.3, 'lonely': 1.2}},
    "c22": {'lost': 'Ingrid', 'bias': {'lonely': 1.2}},
    "c23": {'dread': 'leaveHome', 'bias': {'lonely': 0.8}},
    "c24": {'lost': 'the sergeant', 'dread': 'bitten', 'bias': {'sawDeath': 1.2}},
    "c25": {'dread': 'bitten', 'bias': {'fright': 1.3}},
    "c26": {'bias': {'bored': 1.2}},
    "c27": {'dread': 'alone', 'bias': {'betrayed': 1.3}},
    "c28": {'bias': {'proud': 1.2}},
    "c29": {'bias': {'inspired': 1.2}},
    "c30": {'lost': 'Danny', 'dread': 'alone', 'bias': {'angry': 0.7, 'grief': 1.2}},
}


def cast_of(rec):
    """MC.of: this record's cast row, or None for a random NPC."""
    r = rec.get("roster")
    c = r.get("c") if isinstance(r, dict) else None
    return CAST.get(c) if c is not None else None
