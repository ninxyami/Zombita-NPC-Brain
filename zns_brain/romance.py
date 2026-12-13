"""Romance depth (lane L12, 12-12): the Brain's mirror of shared/ZNS/ZNS_RomanceData.lua.

One rule set for NPC-NPC and NPC-player romance (Living World decision 17). Lua owns the state and the rules; this
module gives the Brain the same answers, so the social model (Living World S1, appraisal.py) can decide who is drawn
to whom exactly as the game does. Parity test: python/tests/test_romance_l12.py (stdlib checks, plus the real Lua
through lupa when it is installed).

    can_romance(v, o)         both adults, an accepted age gap, not family, no Trader / Crow / minor, open both ways
    attraction(f)             0..100 (50 = nothing either way) from tastes, the other's type, personality fit,
                              deeds, an ex and a cast member's guard
    deed_attract(name, taste, ptype, npc=False)   one deed's turn-on or turn-off
    npc_attraction(pv, po, affinity, ...)          the same for two of the Brain's person dicts (appraisal.py's shape)
    leave_step(w, m, since_h), style_of(h), neglect(days), deed_meter(d), talk_gain(g, b), meter_word(m)
"""

import math

from . import cast as CAST

# ------------------------------------------------------------------ who can be romantic at all
ADULT_AGE = 18
GAP_HALF, GAP_PLUS = 2, 7
KIN_TIES = {"sisters", "brothers", "siblings", "cousins", "aunt", "uncle", "godfather", "godmother", "parent", "child"}


def _sex(p):
    s = (p or {}).get("sex")
    return s.lower() if isinstance(s, str) else None


def open_to(p, q):
    to = (p or {}).get("to") or (p or {}).get("attract") or "any"
    qs = _sex(q)
    if to == "any" or q is None or qs is None:
        return True
    if to == "men":
        return qs == "m"
    if to == "women":
        return qs == "f"
    return True


def can_romance(v, o):
    """v, o: {age, sex "f"/"m" (any case), to (or attract) any/men/women, kin, special, minor}."""
    if v is None or o is None:
        return False
    if v.get("special") or o.get("special") or v.get("minor") or o.get("minor") or v.get("kin") or o.get("kin"):
        return False
    a, b = v.get("age"), o.get("age")
    if (a is not None and a < ADULT_AGE) or (b is not None and b < ADULT_AGE):
        return False
    if a is not None and b is not None:
        lo, hi = min(a, b), max(a, b)
        if lo < hi / GAP_HALF + GAP_PLUS:
            return False
    return open_to(v, o) and open_to(o, v)


# ------------------------------------------------------------------ attraction
NEUTRAL = 50
TASTE_K, TASTE_CAP = 3, 20
SHOW_K = 8
TRAIT_K = 10
DEED_LO, DEED_HI = -40, 30
EX_PULL = -10
EX_FEEL = {"torch": 10, "sore": -20, "over": -5}
GUARD_LIKING = 80
COUPLE_ATTRACT = 55
FLIRT_K = 0.4
PLAYER_HITS_MAX, PLAYER_KNOWN_MAX = 6, 3

PTYPE_SHOWS = {
    "survivor": ("reliable",), "coward": (), "loner": ("clever",), "social": ("funny", "generous"),
    "hoarder": ("reliable",), "medic": ("kind",), "scavenger": ("clever",), "grump": ("reliable",),
    "reserved": ("clever",), "quiet": ("kind",), "reckless": ("brave", "funny"), "protector": ("brave", "reliable"),
    "fighter": ("brave",),
}
# = ZNS_DatingData DD.PTYPE_TASTE (a record without its own rec.attr.taste starts from these)
PTYPE_TASTE = {
    "survivor": ("kind", "funny"), "coward": ("brave", "kind"), "loner": ("clever", "reliable"),
    "social": ("funny", "generous"), "hoarder": ("generous", "reliable"), "medic": ("kind", "reliable"),
    "scavenger": ("generous", "clever"), "grump": ("funny", "reliable"), "reserved": ("clever", "kind"),
    "quiet": ("kind", "clever"), "reckless": ("brave", "funny"), "protector": ("brave", "reliable"),
    "fighter": ("brave", "funny"),
}


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def lua_round(x):
    return int(math.floor(x + 0.5))


def shows(viewer_taste, other_ptype):
    return min(2, sum(1 for t in PTYPE_SHOWS.get(other_ptype or "", ()) if t in (viewer_taste or ())))


def player_taste(hits, known):
    return min(hits or 0, PLAYER_HITS_MAX) + min((known or 0) // 2, PLAYER_KNOWN_MAX)


def attraction(f=None):
    """f = {taste, shows, compat, deeds, ex, guard, liking} -> 0..100."""
    f = f or {}
    s = float(NEUTRAL)
    s += clamp((f.get("taste") or 0) * TASTE_K, -TASTE_CAP, TASTE_CAP)
    s += min(2, f.get("shows") or 0) * SHOW_K
    s += (f.get("compat") or 0) * TRAIT_K
    s += clamp(f.get("deeds") or 0, DEED_LO, DEED_HI)
    ex = f.get("ex")
    if ex is not None and ex is not False:
        s += EX_FEEL.get(ex, EX_PULL) if isinstance(ex, str) else EX_PULL
    guard = f.get("guard") or 0
    if guard > 0:
        s -= guard * (1 - clamp((f.get("liking") or 0) / float(GUARD_LIKING), 0, 1))
    return lua_round(clamp(s, 0, 100))


def flirt_tilt(score):
    return lua_round(((NEUTRAL if score is None else score) - NEUTRAL) * FLIRT_K)


ATTRACT_WORDS = [(80, "Really drawn to you"), (65, "Drawn to you"), (36, None), (20, "Not feeling it"),
                 (0, "Put off by you")]


def attract_word(score):
    s = NEUTRAL if score is None else score
    for m, w in ATTRACT_WORDS:
        if s >= m:
            return w
    return None


DEED_ATTRACT = {
    "savedLife": ("brave", 6), "savedFromZombie": ("brave", 3), "compSharedDanger": ("brave", 2),
    "broughtBack": ("brave", 4),
    "treatWounds": ("kind", 3), "helpedUp": ("kind", 1), "letIn": ("kind", 1), "sheltered": ("kind", 1),
    "hosted": ("kind", 1), "answerKind": ("kind", 1), "giftMedicine": ("kind", 1),
    "giftLoved": ("generous", 2), "giftLiked": ("generous", 1), "giftFood": ("generous", 1),
    "giftDrink": ("generous", 1), "tradeGenerous": ("generous", 1),
    "reqDone": ("reliable", 3), "keptPromise": ("reliable", 3), "toldYourHome": ("reliable", 1),
    "shoved": ("cruel", -3), "hit": ("cruel", -8), "knockedDown": ("cruel", -10), "chatRude": ("cruel", -1),
    "answerRude": ("cruel", -1),
    "sawKill": ("killer", -15),
    "compLeftBehind": ("coward", -5), "leftOutside": ("coward", -2),
    "reqFailed": ("unreliable", -3), "brokePromise": ("unreliable", -4),
}
NPC_DEED_ATTRACT = {
    "savedFromZombie": ("brave", 4), "sharedFood": ("generous", 2), "comforted": ("kind", 2), "argued": ("cruel", -2),
}


def deed_attract(name, taste, ptype, npc=False):
    d = (NPC_DEED_ATTRACT if npc else DEED_ATTRACT).get(name or "")
    if d is None:
        return 0
    t, v = d
    taste = taste or ()
    if v > 0:
        return v * 2 if t in taste else v
    if t == "coward":
        if ptype == "coward":
            return 0
        if "brave" in taste:
            v *= 2
    elif t == "killer":
        if ptype in ("fighter", "reckless"):
            v = int(math.ceil(v / 2.0))
    elif t == "cruel":
        if "kind" in taste:
            v = v + int(math.floor(v / 2.0))
    elif t == "unreliable":
        if "reliable" in taste:
            v *= 2
    return v


def add_deeds(cur, delta):
    return clamp((cur or 0) + (delta or 0), DEED_LO, DEED_HI)


# ------------------------------------------------------------------ the partner meter
METER_START, METER_MAX = 60, 100
METER_HOUR, METER_DAY_MAX = 2, 8
NEGLECT_H = 24
NEGLECT_BASE, NEGLECT_STEP, NEGLECT_MAX = 4, 2, 10
PROMISE_MIN_H, PROMISE_H = 4, 24
TALK_GAP_H, TALK_METER = 24, 15
TALK_WORDS, FLIRT_WORDS = 4, 2
WARN = (35, 25)
LEAVE_M = 15
WARN_GAP_H = 48
WARN_CLEAR = 50
WARN_LATE_H = 24
HIST_MIN = 3
METER = {"dateGreat": 6, "dateNice": 3, "dateAwkward": 0, "dateZombies": 2, "dateLeft": -8, "anniversary": 5,
         "hug": 1, "pair": 2, "jealous": -15, "keptPromise": 8, "brokePromise": -10, "promise": 0, "talk": 15,
         "flirt": 1, "becamePartners": 5, "movedIn": 5, "gift": 2}


def deed_meter(delta):
    if not delta:
        return 0
    if delta > 0:
        return min(5, int(math.ceil(delta / 2.0)))
    return max(-25, delta)


def neglect(days):
    if (days or 0) < 1:
        return 0
    return min(NEGLECT_MAX, NEGLECT_BASE + NEGLECT_STEP * (days - 1))


def leave_step(w, m, since_h):
    w = w or 0
    if m is None:
        return None
    if w > 0 and m > WARN_CLEAR:
        return "clear"
    if w == 0 and m <= WARN[0]:
        return "warn1"
    if w == 1 and m <= WARN[1] and (since_h or 0) >= WARN_GAP_H:
        return "warn2"
    if w >= 2 and m <= LEAVE_M and (since_h or 0) >= WARN_GAP_H:
        return "leave"
    return None


def talk_gain(g, b):
    if (b or 0) > (g or 0):
        return TALK_METER // 2
    return TALK_METER


METER_WORDS = [(80, "happy together"), (60, "doing well"), (36, "could be better"), (26, "feels neglected"),
               (0, "thinking about leaving")]


def meter_word(m):
    v = METER_START if m is None else m
    for lo, w in METER_WORDS:
        if v >= lo:
            return w
    return METER_WORDS[-1][1]


# ------------------------------------------------------------------ style
STYLE_MIN = 4
STYLE_WORDS = {"new": "still new", "steady": "steady", "sweet": "sweet on each other",
               "stormy": "stormy, up and down", "strained": "strained", "easy": "easygoing"}


def style_of(h=None):
    """h = {g, b, w, a} (or the record's hg, hb, hw, ha)."""
    h = h or {}
    g = h.get("g", h.get("hg")) or 0
    b = h.get("b", h.get("hb")) or 0
    w = h.get("w", h.get("hw")) or 0
    a = h.get("a", h.get("ha")) or 0
    n = g + b
    if n < STYLE_MIN:
        return "new"
    if w >= 4 and w * 3 >= n:
        return "stormy"
    if b > g:
        return "strained"
    if b * 4 <= g and a * 2 >= g:
        return "sweet"
    if b * 4 <= g:
        return "steady"
    return "easy"


# ------------------------------------------------------------------ the cast (= RO.CAST)
CAST = {
    "c01": {"to": "men", "guard": 10, "ex": {"c09": "over"}, "past": "her husband Dale"},
    "c05": {"to": "men", "guard": 30, "past": "her husband Arthur"},
    "c07": {"to": "men", "guard": 10, "ex": {"c16": "sore"}},
    "c09": {"to": "women", "guard": 15, "ex": {"c01": "torch"}},
    "c11": {"to": "women", "guard": 20, "past": "his fiancee Simone"},
    "c13": {"minor": True},
    "c15": {"to": "women", "ex": {"c26": "torch"}},
    "c16": {"to": "women", "ex": {"c07": "sore"}},
    "c17": {"to": "women", "guard": 5, "past": "his wife, before any of this"},
    "c20": {"to": "men", "guard": 20, "past": "his partner Daniel"},
    "c22": {"to": "women", "guard": 20, "past": "his wife Ingrid"},
    "c26": {"to": "men", "ex": {"c15": "over"}, "shy": 10},
    "c27": {"to": "women", "guard": 15, "past": "his wife Eleanor"},
}


def cast_row(c):
    return CAST.get(c) if c else None


def cast_ex(c, other_c):
    row = cast_row(c)
    return (row.get("ex") or {}).get(other_c) if row and other_c else None


# ------------------------------------------------------------------ for the social model (Living World S1)
def _cast_id(p):
    c = (p or {}).get("cast")
    if c:
        return c
    pid = (p or {}).get("id")
    return pid if isinstance(pid, str) and len(pid) == 3 and pid[0] == "c" and pid[1:].isdigit() else None


def person_facts(p, kin=False):
    """A Brain person dict (appraisal.py's shape) as can_romance facts. A cast member written as a minor is one."""
    p = p or {}
    row = cast_row(_cast_id(p)) or {}
    return {"age": p.get("age"), "sex": p.get("sex"), "to": p.get("attract") or "any", "kin": bool(kin),
            "special": bool(p.get("trader") or p.get("crow")), "minor": bool(row.get("minor"))}


def can_romance_people(pv, po, kin=False):
    return can_romance(person_facts(pv, kin), person_facts(po, kin))


def npc_attraction(pv, po, affinity=None, deeds=0, ex=None, liking=0, taste_score=None):
    """How much pv is drawn to po (0..100), the same rule as Lua's ZNS_Romance.npcAttraction.
    affinity = So.compat (appraisal.affinity), deeds = what pv saw po do (add_deeds / deed_attract), ex = True for
    an ex (L3's label) when the cast says nothing, liking = pv's liking for po (a guard fades with it).
    taste_score = the pair's L2 score; None reads it from cast.taste_pair when both have tastes."""
    vt = (pv or {}).get("dating_taste") or PTYPE_TASTE.get((pv or {}).get("ptype"), ())
    if taste_score is None:
        ra, rb = _taste_rec(pv), _taste_rec(po)
        taste_score = CAST.taste_pair(ra, rb) if ra is not None and rb is not None else 0
    cv, co = _cast_id(pv), _cast_id(po)
    feel = cast_ex(cv, co)
    if feel is None and ex:
        feel = True
    row = cast_row(cv) or {}
    return attraction({"taste": taste_score, "shows": shows(vt, (po or {}).get("ptype")), "compat": affinity,
                       "deeds": deeds, "ex": feel, "guard": row.get("guard", 0), "liking": liking})


def couple_ready(pv, po, affinity=None, deeds_vo=0, deeds_ov=0, kin=False):
    """Both may, and both are drawn at least COUPLE_ATTRACT (Lua's Rx.npcCanCouple with romance depth on)."""
    if not can_romance_people(pv, po, kin):
        return False
    return (npc_attraction(pv, po, affinity, deeds_vo) >= COUPLE_ATTRACT
            and npc_attraction(po, pv, affinity, deeds_ov) >= COUPLE_ATTRACT)


def _taste_rec(p):
    """A person's tastes in the shape cast.taste_pair reads (= appraisal._taste_rec), or None."""
    p = p or {}
    if isinstance(p.get("taste"), dict):
        return {"taste": p["taste"]}
    t = p.get("tastes")
    if isinstance(t, dict):
        return {"taste": {"l": t.get("likes") or [], "d": t.get("dislikes") or []}}
    return None
