"""The daily planner (brain part 4): a port of ZNS_Planner.lua, The Sims style.

Every action "advertises" what it gives to each need; the planner scores them against need urgency, personality,
mood and danger, then picks the best. Same actions, same numbers, same tie-break (sorted names, first wins) as Lua.
Reflexes (part 2) stay in Lua and interrupt whatever this picks.

Input is the shared format: `rec` is an NPC record (schema.py), `ctx` is what Lua's senses report, same keys the
Lua planner reads: hour, atHome, danger, loot {x,y,z}, freeHouse {x,y,z}, friend {who}, jitter, courage (0..100,
ZNS_Personality: type + traits + state), hunt {x,y,z,n,drive} (brave types allowed to go clear zombies, ZNS_Patrol),
pref {ACTION: +/- score} (the personality type's small leanings).

Random source: Lua adds `ZombRand(100) / 100 * ctx.jitter` to each doable action, in sorted name order, only when
jitter > 0. Pass `rand(n)` (0..n-1) to do the same here. Exact parity with a Lua run needs the same rand sequence;
with jitter 0 (or rand None) the choice is deterministic on both sides.
"""

from . import intents
from .schema import clamp, _or

IDLE_BASE = 0.05
INTENT_TTL = 600
# stuck tasks 11-27 (docs/STUCK_TASKS_2026-11-27.md), the same as ZNS_Planner.lua: WASH and COOK give a little comfort /
# fun besides their need (and WASH a tidiness bonus), so with the need full they still beat IDLE and the NPC washed
# (cooked) again and again. They are only offered below these.
WASH_BELOW = 90           # hygiene
COOK_BELOW = 90           # hunger


def _truthy(v):
    """Lua truthiness: only nil and false are false. ctx.atHome = 0 is TRUE in Lua."""
    return v is not None and v is not False


def urgency(v):
    """How badly a need wants filling: low values matter much more (100 = full, 0 = desperate)."""
    u = (100 - clamp(_or(v, 50), 0, 100)) / 100
    return u * u


def _trait(rec, name):
    return _or(rec["traits"].get(name), 50) / 100


def _grit(rec, ctx):
    """How much danger weighs: ctx.courage (0..100) when the senses sent it, else the bravery trait."""
    c = ctx.get("courage")
    if c is not None:
        return clamp(c, 0, 100) / 100
    return _trait(rec, "bravery")


def _hunt_bonus(rec, ctx):
    h = ctx["hunt"]
    return (_grit(rec, ctx) - 0.55) * 0.8 + _or(h.get("drive"), 0) * 0.3 + min(_or(h.get("n"), 0), 5) * 0.04


def _night(ctx):
    h = ctx.get("hour")
    return h is not None and (h >= 21 or h < 6)


def _sleep_time(ctx):
    """Its own sleep time when the senses sent its day (ZNS_Routine: early birds, night owls), else plain night."""
    r = ctx.get("routine")
    if r is not None and r.get("sleepy") is not None:
        return r["sleepy"]
    return _night(ctx)


def _spot_params(t, drop_name=False):
    """A routine spot as intent params; missing fields stay out (Lua drops nil)."""
    p = {"name": None if drop_name else t.get("name"), "x": t.get("x"), "y": t.get("y"), "z": t.get("z"),
         "fx": t.get("fx"), "fy": t.get("fy"), "h": t.get("h")}
    return {k: v for k, v in p.items() if v is not None}


def _routine(ctx, key):
    r = ctx.get("routine")
    return r.get(key) if r is not None else None


def _sleep_intent(rec, ctx):
    b = _routine(ctx, "bed")
    if b is None:
        return ("SLEEP", {})
    return ("SLEEP", _spot_params(b, drop_name=True))


def _food(rec):
    return _or(rec["supplies"].get("food"), 0)


def _water(rec):
    return _or(rec["supplies"].get("water"), 0)


def _xyz(spot):
    p = {"x": spot.get("x"), "y": spot.get("y"), "z": spot.get("z")}
    return {k: v for k, v in p.items() if v is not None}   # Lua drops nil fields


def _visit_ok(rec, ctx):
    friend = ctx.get("friend")
    if friend is None or _night(ctx):
        return False
    r = rec["rel"].get(friend.get("who"))
    return r is not None and _or(r.get("familiarity"), 0) >= 10 and _or(r.get("trust"), 0) >= 0


def _visit_bonus(rec, ctx):
    r = rec["rel"][ctx["friend"]["who"]]
    return (_trait(rec, "sociability") - 0.5) * 0.4 + (_or(r.get("liking"), 0) / 100) * 0.3


# action = gives {need: points}, risk 0..1, ok(rec, ctx), bonus(rec, ctx), intent(rec, ctx) -> (name, params),
#          use {food: n, water: n}, lowStock
ACTIONS = {
    "EAT": {
        "gives": {"hunger": 40}, "risk": 0, "use": {"food": 1},
        "ok": lambda rec, ctx: _food(rec) > 0,
        "intent": lambda rec, ctx: ("EAT", {}),
    },
    "DRINK": {
        "gives": {"thirst": 45}, "risk": 0, "use": {"water": 1},
        "ok": lambda rec, ctx: _water(rec) > 0,
        "intent": lambda rec, ctx: ("DRINK", {}),
    },
    "COOK": {
        "gives": {"hunger": 60, "fun": 8, "comfort": 5}, "risk": 0.05, "use": {"food": 1},
        "ok": lambda rec, ctx: (_truthy(ctx.get("atHome")) and _food(rec) > 0
                                and _or(rec["needs"].get("energy"), 0) > 20
                                and _or(rec["needs"].get("hunger"), 50) < COOK_BELOW),
        "intent": lambda rec, ctx: ("COOK", {}),
    },
    "SLEEP": {
        "gives": {"energy": 80, "comfort": 10}, "risk": 0,
        "ok": lambda rec, ctx: _truthy(ctx.get("atHome")),
        "bonus": lambda rec, ctx: 0.3 if _truthy(_sleep_time(ctx)) else -0.1,
        "intent": _sleep_intent,
    },
    # the daily rhythm (ZNS_Routine sends ctx.routine): a hobby, a chore the house needs, a night watch.
    # bonus = how much its day and personality want it now; the executor fills its own needs (noFill).
    "HOBBY": {
        "gives": {"fun": 25, "comfort": 10}, "risk": 0.05, "noFill": True,
        "ok": lambda rec, ctx: _routine(ctx, "hobby") is not None,
        "bonus": lambda rec, ctx: _or(_routine(ctx, "hobby").get("bonus"), 0),
        "intent": lambda rec, ctx: ("HOBBY", _spot_params(_routine(ctx, "hobby"))),
    },
    "CHORE": {
        "gives": {"comfort": 15, "safety": 10}, "risk": 0.05, "noFill": True,
        "ok": lambda rec, ctx: _routine(ctx, "chore") is not None,
        "bonus": lambda rec, ctx: _or(_routine(ctx, "chore").get("bonus"), 0),
        "intent": lambda rec, ctx: ("CHORE", _spot_params(_routine(ctx, "chore"))),
    },
    "GUARD": {
        "gives": {"safety": 30}, "risk": 0,
        "ok": lambda rec, ctx: _routine(ctx, "guard") is not None,
        "bonus": lambda rec, ctx: _or(_routine(ctx, "guard").get("bonus"), 0),
        "intent": lambda rec, ctx: ("GUARD", _spot_params(_routine(ctx, "guard"), drop_name=True)),
    },
    "WASH": {
        "gives": {"hygiene": 50, "comfort": 5}, "risk": 0,
        "ok": lambda rec, ctx: _truthy(ctx.get("atHome")) and _or(rec["needs"].get("hygiene"), 50) < WASH_BELOW,
        "bonus": lambda rec, ctx: (_trait(rec, "tidiness") - 0.5) * 0.2,
        "intent": lambda rec, ctx: ("WASH", {}),
    },
    "LOOT": {
        # looting fills the stock, so it advertises the needs the stock feeds
        "gives": {"hunger": 30, "thirst": 30, "fun": 5}, "risk": 0.6,
        "ok": lambda rec, ctx: ctx.get("loot") is not None and not _night(ctx),
        "bonus": lambda rec, ctx: (_trait(rec, "greed") - 0.5) * 0.3 + (_trait(rec, "curiosity") - 0.5) * 0.2,
        "lowStock": True,
        "intent": lambda rec, ctx: ("LOOT", _xyz(ctx["loot"])),
    },
    "GO_HOME": {
        "gives": {"safety": 30, "comfort": 15}, "risk": 0.2,
        "ok": lambda rec, ctx: rec.get("home") is not None and not _truthy(ctx.get("atHome")),
        "bonus": lambda rec, ctx: 0.4 if _night(ctx) else 0,
        "intent": lambda rec, ctx: ("GO_HOME", {}),
    },
    "CLAIM_HOME": {
        "gives": {"safety": 60, "comfort": 40}, "risk": 0.3,
        "ok": lambda rec, ctx: rec.get("home") is None and ctx.get("freeHouse") is not None,
        "bonus": lambda rec, ctx: 0.5,     # having no home at all is its own pressure
        "intent": lambda rec, ctx: ("CLAIM_HOME", _xyz(ctx["freeHouse"])),
    },
    "HIDE": {
        "gives": {"safety": 50}, "risk": 0,
        "ok": lambda rec, ctx: _or(ctx.get("danger"), 0) > 0.2,
        "bonus": lambda rec, ctx: _or(ctx.get("danger"), 0) * (1.2 - _grit(rec, ctx)),
        "intent": lambda rec, ctx: ("HIDE", {}),
    },
    "CLEAR_ZOMBIES": {
        # brave types only: the senses send ctx.hunt (ZNS_Patrol) when they're armed, healthy, fed and it's light
        "gives": {"safety": 25, "fun": 10}, "risk": 0.5,
        "ok": lambda rec, ctx: ctx.get("hunt") is not None,
        "bonus": _hunt_bonus,
        "intent": lambda rec, ctx: ("CLEAR_ZOMBIES", _xyz(ctx["hunt"])),
    },
    "VISIT": {
        "gives": {"social": 45, "fun": 15}, "risk": 0.4,
        "ok": _visit_ok,
        "bonus": _visit_bonus,
        "intent": lambda rec, ctx: ("VISIT", {"who": ctx["friend"]["who"]}),
    },
    "IDLE": {
        # the "nothing pressing" baseline: an action must beat this to be worth getting up for
        "gives": {"fun": 3}, "risk": 0,
        "ok": lambda rec, ctx: True,
        "bonus": lambda rec, ctx: IDLE_BASE,
        "intent": lambda rec, ctx: ("IDLE", {"seconds": 30}),
    },
}

ACTION_NAMES = sorted(ACTIONS)   # stable order, ties go to the first name (Lua table.sort on the same strings)


def add_action(name, act, variety=None):
    """The hook for new actions (= ZNS_Planner P.addAction; Living World P2): the ACTIONS shape, plus its variety row
    when it is leisure (never for survival). Lua must add the same action with the same numbers."""
    if not isinstance(name, str) or not isinstance(act, dict) or not isinstance(act.get("gives"), dict) \
            or not callable(act.get("ok")) or not callable(act.get("intent")):
        return False
    ACTIONS[name] = act
    ACTION_NAMES[:] = sorted(ACTIONS)
    if isinstance(variety, dict):
        VARIETY[name] = variety
    return True

# build 19: the routine's own lengths in real seconds (= ZNS_RoutineData RD.HOBBIES / RD.CHORES ms / 1000; the test
# test_senses_build2.py reads the Lua file and compares). The Pulse length (priors.Priors.bout_seconds) scales these,
# and Lua keeps the result within ZNS_Brain Br.LEN_MIN..LEN_MAX times its own length.
ROUTINE_S = {
    "HOBBY": {"reading": 90, "coffee": 60, "guitar": 80, "gardening": 90, "fishing": 120, "tinkering": 80,
              "window": 50, "radio": 70, "diary": 40},
    "CHORE": {"cleaning": 60, "boarding": 45, "plot": 70, "rain": 50, "curtains": 8, "sheets": 20},
}
LEN_MIN, LEN_MAX = 0.5, 2.0      # = Br.LEN_MIN, Br.LEN_MAX


def routine_seconds(name, p):
    """The routine's own length of a HOBBY or CHORE (real seconds), or None for anything else."""
    return ROUTINE_S.get(name, {}).get(str((p or {}).get("name") or "").lower())


# build 2: going to look (INVESTIGATE, an adviser's offer from ZNS_Awareness). Lua has already rolled who goes (its
# curiosity and bravery, the Pulse approach share); this is the same lean in the engine's scores, so a curious, brave
# NPC takes the look over a hobby and a timid one would rather not (Aw.roll: night only matters under bravery 65).
INV_CURIOUS = 0.3
INV_BRAVE = 0.2
INV_NIGHT = -0.1
INV_NIGHT_BRAVE = 0.65


def investigate_lean(rec, ctx):
    """How much this NPC's personality wants to go and look now: about -0.35 .. +0.25."""
    lean = (_trait(rec, "curiosity") - 0.5) * INV_CURIOUS + (_grit(rec, ctx) - 0.5) * INV_BRAVE
    if _night(ctx) and _grit(rec, ctx) < INV_NIGHT_BRAVE:
        lean += INV_NIGHT
    return lean


# emotions (ZNS_Mood: rec.emo, rec.emoLv 1..3) lean the day; same table as P.EMO_LEAN in ZNS_Planner.lua
EMO_LEAN = {
    "scared": {"HIDE": 0.2, "GO_HOME": 0.15, "LOOT": -0.15, "CLEAR_ZOMBIES": -0.25, "VISIT": -0.05},
    "angry": {"CLEAR_ZOMBIES": 0.15, "CHORE": 0.08, "VISIT": -0.1, "IDLE": -0.05},
    "sad": {"GO_HOME": 0.1, "VISIT": 0.08, "HOBBY": -0.05, "LOOT": -0.05},
    "grieving": {"GO_HOME": 0.12, "VISIT": 0.1, "SLEEP": 0.05, "LOOT": -0.1, "HOBBY": -0.1, "CLEAR_ZOMBIES": -0.1},
    "tense": {"GUARD": 0.12, "CHORE": 0.05, "HIDE": 0.05, "IDLE": -0.03},
    "uncomfortable": {"WASH": 0.1, "GO_HOME": 0.08, "SLEEP": 0.05},
    "happy": {"VISIT": 0.06, "HOBBY": 0.05},
    "flirty": {"VISIT": 0.1},
    "confident": {"CLEAR_ZOMBIES": 0.12, "LOOT": 0.08, "HIDE": -0.05},
    "playful": {"HOBBY": 0.1, "VISIT": 0.1, "IDLE": -0.03},
    "inspired": {"HOBBY": 0.15, "CHORE": 0.06},
    "bored": {"HOBBY": 0.15, "VISIT": 0.08, "LOOT": 0.05, "IDLE": -0.05},
}
EMO_LEVEL = [0.5, 1, 1.5]


def _emo_lean(rec, name):
    e = rec.get("emo")
    lean = EMO_LEAN.get(e) if e is not None else None
    if lean is None or lean.get(name) is None:
        return 0
    lv = _or(rec.get("emoLv"), 1)
    # Lua: P.EMO_LEVEL[lv] or 1 (2.0 indexes like 2; anything else misses)
    whole = isinstance(lv, (int, float)) and not isinstance(lv, bool) and lv == int(lv)
    mult = EMO_LEVEL[int(lv) - 1] if whole and 1 <= lv <= len(EMO_LEVEL) else 1
    return lean[name] * mult


# variety (lane L5, 12-12, docs/LANE_L5_2026-12-12.md): the same rule as ZNS_Planner.lua P.VARIETY / P.variety. A
# positive list: survival acts are never here. cd = game hours the same one (hobby, chore, person) is not picked on its
# own again; damp = score taken per recent use of the kind (at most DAMP_N), fading over dampH; a liked one x LIKE; a
# disliked one never on its own. Input: ctx["variety"] = {gh, used {key: {h, n}}, likes {key: true}, hates {...}}.
VARIETY = {
    "HOBBY": {"cd": 3, "damp": 0.04, "dampH": 4},
    "CHORE": {"cd": 2, "damp": 0.03, "dampH": 3},
    "WASH": {"cd": 4, "damp": 0.05, "dampH": 6},
    "VISIT": {"cd": 8, "damp": 0.08, "dampH": 12},
    "TALK": {"cd": 2, "damp": 0.05, "dampH": 4},
    "SMALL": {"cd": 2, "damp": 0.04, "dampH": 4},
    "GATHER": {"cd": 4, "damp": 0.08, "dampH": 8},
    "COMMUNITY": {"cd": 3, "damp": 0.06, "dampH": 6},
    "LEARN": {"cd": 4, "damp": 0.06, "dampH": 8},
    "DATE": {"cd": 6, "damp": 0.05, "dampH": 12},
}
CD_SPOT = {"HOBBY:warmup": 1}     # = P.CD_SPOT: warming up when cold is half survival, only a short wait
DAMP_N = 3
LIKE = 0.5
USED_MAX = 12


def _lua_str(v):
    """Lua tostring for the key parts we see (names, ids, whole numbers)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v == int(v):
        return str(int(v)) if abs(v) < 1e15 else repr(v)
    return str(v)


def variety_keys(name, p):
    """The keys an act is counted under: its kind, and its kind with what (a hobby's name, a person), else None."""
    if not p:
        return name, None
    if p.get("name") is not None:
        return name, name + ":" + _lua_str(p["name"])
    if p.get("who") is not None:
        return name, name + "@" + _lua_str(p["who"])
    return name, None


def variety(rec, ctx, name, p):
    """None = not on its own now (a dislike, or the same one too soon), else a number (<= 0) added to its score."""
    V = ctx.get("variety")
    v = VARIETY.get(name)
    if V is None or v is None:
        return 0
    # a food run is survival until both food and water are stocked (no food but plenty of water is still hungry)
    if v.get("stocked") is not None and (_food(rec) < v["stocked"] or _water(rec) < v["stocked"]):
        return 0
    k1, k2 = variety_keys(name, p)
    hates, likes, used = V.get("hates") or {}, V.get("likes") or {}, V.get("used") or {}
    if _truthy(hates.get(k1)) or (k2 is not None and _truthy(hates.get(k2))):
        return None
    liked = _truthy(likes.get(k1)) or (k2 is not None and _truthy(likes.get(k2)))
    mul = LIKE if liked else 1
    gh = _or(V.get("gh"), 0)
    if v.get("cd") is not None and k2 is not None:
        u = used.get(k2)
        cd = CD_SPOT.get(k2, v["cd"])
        if u is not None and u.get("h") is not None and gh - u["h"] < cd * mul:
            return None
    u = used.get(k1)
    if u is None or u.get("h") is None:
        return 0
    age = gh - u["h"]
    if age < 0:
        age = 0
    if age >= v["dampH"]:
        return 0
    return -v["damp"] * mul * min(_or(u.get("n"), 1), DAMP_N) * (1 - age / v["dampH"])


def note_use(rec, name, p, gh):
    """An act started on its own: counted under both keys (= P.noteUse; Lua keeps rec.used, this is for tests/sims)."""
    v = VARIETY.get(name)
    if v is None:
        return
    used = rec.setdefault("used", {})
    for k in variety_keys(name, p):
        if k is None:
            continue
        u = used.get(k)
        if u is not None and u.get("h") is not None and gh - u["h"] < v["dampH"]:
            u["h"], u["n"] = gh, min(_or(u.get("n"), 1) + 1, DAMP_N)
        else:
            used[k] = {"h": gh, "n": 1}
    if len(used) > USED_MAX:
        order = sorted(used, key=lambda k: (used[k].get("h", -1) if isinstance(used[k], dict) else -1, k))
        for k in order[:len(used) - USED_MAX]:
            del used[k]


# who to go and talk to (= ZNS_Planner.lua P.SOCIAL / P.socialScore): a neighbour nearby beats a friend across town
SOCIAL = {"range": 40, "near": 12, "friendLiking": 30, "friendTrust": 20, "knownFam": 8, "rivalLiking": -25,
          "likeW": 0.006, "famW": 0.004, "trustW": 0.002, "partner": 0.3, "distW": 1.0,
          "tie": 0.2}      # a cast tie it likes (rel.tie): sought first, worth a walk when lonely


def social_score(rel, d, partner, lonely):
    """None = not someone it walks over to now, else a score (higher is better). d = tiles away."""
    S = SOCIAL
    if rel is None or d is None or d > S["range"]:
        return None
    liking, trust, fam = _or(rel.get("liking"), 0), _or(rel.get("trust"), 0), _or(rel.get("familiarity"), 0)
    if liking <= S["rivalLiking"]:
        return None
    friend = liking >= S["friendLiking"] and trust >= S["friendTrust"]
    tie = rel.get("tie") is not None and liking > 0
    if not partner:
        if not lonely:
            return None
        if not friend and not tie and not (fam >= S["knownFam"] and d <= S["near"]):
            return None
    s = liking * S["likeW"] + fam * S["famW"] + trust * S["trustW"] - (d / S["range"]) * S["distW"]
    if partner:
        s = s + S["partner"]
    if tie:
        s = s + S["tie"]
    return s


def score(rec, ctx, name):
    """Score one action; None if it can't be done now."""
    a = ACTIONS.get(name)
    if a is None or not a["ok"](rec, ctx):
        return None
    # variety (L5): a disliked one, or the same one done too soon, is not picked on its own
    vadj = 0
    if ctx.get("variety") is not None and name in VARIETY:
        _iname, ip = a["intent"](rec, ctx)
        vadj = variety(rec, ctx, name, ip)
        if vadj is None:
            return None
    s = 0
    needs = rec["needs"]
    for need in sorted(a["gives"]):     # sorted, like the Lua planner (the same float sum on both sides)
        pts = a["gives"][need]
        # only what's missing counts: drinking when barely thirsty is worth little
        missing = 100 - clamp(_or(needs.get(need), 50), 0, 100)
        s = s + urgency(needs.get(need)) * (min(pts, missing) / 50)
    if a.get("lowStock"):
        # looting matters more the emptier the stock is
        stock = _food(rec) + _water(rec)
        s = s * (1.6 if stock == 0 else (1.0 if stock < 3 else 0.4))
    # danger: brave NPCs weigh risk less
    risk_weight = _or(ctx.get("danger"), 0) * (1.5 - _grit(rec, ctx)) + 0.1
    s = s - a["risk"] * risk_weight
    # a bad mood makes everything except comfort actions less attractive
    mood = _or(rec.get("moodScore"), 60) / 100
    if "comfort" not in a["gives"] and "safety" not in a["gives"]:
        s = s * (0.6 + 0.4 * mood)
    if "bonus" in a:
        s = s + a["bonus"](rec, ctx)
    # personality: small per-action leanings (ZNS_Personality type.plan, sent as ctx.pref by ZNS_Patrol.senses)
    pref = ctx.get("pref")
    if pref is not None and pref.get(name) is not None:
        s = s + pref[name]
    # emotion: the dominant one from the moodlets (ZNS_Mood), stronger = leans harder
    s = s + _emo_lean(rec, name)
    # mood drives (study row 1.3): what its feeling pulls it toward, sent ready-made (ZNS_Variety from MoodData)
    # and a cast member's own leans (its job and story: ZNS_CastPlanData, 12-13), the same way
    V = ctx.get("variety")
    if V is not None and (V.get("drive") is not None or V.get("lean") is not None):
        _dn, dp = a["intent"](rec, ctx)
        k1, k2 = variety_keys(name, dp)
        for t in (V.get("drive"), V.get("lean")):
            if t is not None:
                if t.get(k1) is not None:
                    s = s + t[k1]
                if k2 is not None and t.get(k2) is not None:
                    s = s + t[k2]
    return s + vadj


def scores(rec, ctx):
    """Every doable action's score (no jitter), for debugging and the parity tests."""
    out = {}
    for name in ACTION_NAMES:
        s = score(rec, ctx, name)
        if s is not None:
            out[name] = s
    return out


def choose(rec, ctx, now=0, rand=None, source="python", seq=0):
    """Pick the best action. Returns (name, score, intent). `source` is "python" for the big brain; the Lua planner
    stamps "lua". `rand(n)` -> 0..n-1 is only called when ctx.jitter > 0, once per doable action in name order."""
    best_name, best_score = None, None
    jitter = ctx.get("jitter")
    for name in ACTION_NAMES:
        s = score(rec, ctx, name)
        if s is not None:
            if _truthy(jitter) and jitter > 0 and rand is not None:
                s = s + rand(100) / 100 * jitter
            if best_score is None or s > best_score:
                best_name, best_score = name, s
    iname, params = ACTIONS[best_name]["intent"](rec, ctx)
    return best_name, best_score, intents.make(rec["id"], iname, params, source, _or(now, 0), INTENT_TTL, seq)


def complete(rec, name):
    """When an intent finishes well: fill the needs it advertised and use up the stock."""
    a = ACTIONS.get(name)
    if a is None:
        return
    for need, pts in a["gives"].items():
        if name != "LOOT" and not a.get("noFill"):
            rec["needs"][need] = clamp(_or(rec["needs"].get(need), 50) + pts, 0, 100)
    for k, n in a.get("use", {}).items():
        rec["supplies"][k] = max(0, _or(rec["supplies"].get(k), 0) - n)
    if name == "LOOT":
        rec["supplies"]["food"] = _food(rec) + 2
        rec["supplies"]["water"] = _water(rec) + 2

