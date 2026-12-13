"""More fears and reacting wants (lane L10, 12-12; docs/SIMS4_STUDY_2026-12-12.md rows 4.4 and 4.2): the Python mirror.

Lua owns the state and the rules (shared/ZNS/ZNS_WantsData.lua + ZNS_Wants.lua, server ZNS_WantsLife.lua) and works
alone. The Brain does not roll wants or fears itself: Lua picks them, and they reach the engine three ways, all
already read by the Brain:
  - their planner leanings in ctx.pref (planner.py scores with them),
  - the courage they take in ctx.courage (Pe.courage with the "fears" source),
  - the places an NPC fears in ctx.memPlaces as { k = "fear", x, y, n, avoid = true } (mind.py avoid_spots and
    _memory_places keep loot runs and trips away from them, like a place of loss),
  - and the ids in rec.story (ZNS_Wants.view: fears with lv and, for a place fear, x / y; react = a reacting want).
This module mirrors the shared rule (odds by type, earned traits, tastes, beaten, immune; courage; refusals; reacting
wants; feared places) so Python can explain, simulate and test the same numbers. tests/test_fears_parity.py runs the
real Lua next to it (lupa).
"""

import math

# ----------------------------------------------------------------------------------------------------- the data
# fear id -> what sets it off (when), courage per strength, its own type odds, cure, dusk bonus, refusals, place
FEARS = {
    "dark": {"when": "nightOut", "refuse": {"night"}},
    "alone": {"when": "alone", "types": {"loner": 0.3, "social": 1.6}},
    "leaveHome": {"when": "awayHome", "types": {"hoarder": 1.5, "scavenger": 0.5}, "refuse": {"away"}},
    "bitten": {"when": "zombies", "courage": 2},
    "shutIn": {"when": "hiding"},
    "horde": {"when": "horde", "courage": 2, "types": {"fighter": 0.5, "protector": 0.8}},
    "place": {"when": "nearPlace", "place": True, "dusk": 2},
    "fire": {"when": "fire", "refuse": {"fire"}},
    "water": {"when": "water", "refuse": {"fishing"}},
    "dogs": {"when": "dogs"},
    "crowds": {"when": "crowd", "types": {"loner": 1.6, "social": 0.4}, "refuse": {"gathering"}},
    "judged": {"when": "mean", "cure": "kind", "types": {"grump": 0.6, "social": 1.3}},
    "hopeless": {"when": "daily", "cure": "want", "types": {"survivor": 0.7, "reckless": 0.6}},
}
# the fear's words (WA.FEARS label; {place} = the place fear's own words), for prompts and explanations
LABELS = {
    "dark": "Scared of the dark", "alone": "Afraid of being alone", "leaveHome": "Afraid to leave home",
    "bitten": "Terrified of getting bitten", "shutIn": "Scared of being shut in",
    "horde": "Terrified of hordes", "place": "Scared of going back to {place}", "fire": "Scared of fire",
    "water": "Scared of deep water", "dogs": "Scared of dogs", "crowds": "Uneasy in a crowd",
    "judged": "Afraid of what people think", "hopeless": "Afraid nothing will get better",
}
FEAR_TYPES = {"fighter": 0.4, "protector": 0.6, "reckless": 0.6, "coward": 1.8, "quiet": 1.1, "reserved": 1.1}
FEAR_MAX_PCT = 95
FEAR_EARNED = {
    "hardened": {"all": 0.5}, "toughSkin": {"bitten": 0.6, "horde": 0.7}, "steady": {"bitten": 0.8, "fire": 0.8},
    "dependable": {"hopeless": 0.6}, "loyal": {"alone": 0.8},
    "lostTooMany": {"alone": 1.6, "hopeless": 1.3}, "neverAgain": {"crowds": 1.5, "judged": 1.5, "alone": 0.7},
    "leftBehind": {"alone": 1.5, "hopeless": 1.3}, "rattled": {"all": 1.4},
    "facedIt": {"all": 0.6},
    "nightOwl": {"dark": 0.3}, "homebody": {"leaveHome": 1.5}, "wanderer": {"leaveHome": 0.4, "shutIn": 1.3},
    "loner": {"alone": 0.4, "crowds": 1.4}, "peoplePerson": {"alone": 1.4, "crowds": 0.4},
    "thrillSeeker": {"all": 0.9, "horde": 0.7},
}
FEAR_TASTE = {
    "dark": {"d": {"p_dark": 1.6}, "l": {"p_night": 0.5}},
    "water": {"d": {"p_river": 1.5}, "l": {"p_river": 0.5, "h_fishing": 0.6}},
    "leaveHome": {"l": {"p_road": 0.6}},
    "crowds": {"l": {"m_quiet": 1.3}},
}
BEATEN_MULT = 0.5
IMMUNE_H = 48
COURAGE_MAX = 6
PLACE_R = 20
FEARS_MAX = 2
PLACE_WORDS_MAX = 32
PLACE_ANY = "that place"

# what the world does -> (fear, cause, chance %); a row with a night fear has it in FEAR_FROM_WORLD_NIGHT (the
# tuple then holds the day fear)
FEAR_FROM_WORLD = {
    "horde": ("horde", "horde", 30), "burned": ("fire", "fire", 70), "dogs": ("dogs", "dog", 30),
    "water": ("water", "water", 40), "nightAttack": ("dark", "nightAttack", 25), "judged": ("judged", "cruel", 60),
    "hopeless": ("hopeless", "nothingRight", 10),
    "boss": ("bitten", "boss", 20),     # saw a boss (lane BOSSREACT)
}
FEAR_FROM_WORLD_NIGHT = {"boss": "dark"}
PLACE_FROM = {"mood": {"nearDeath": 40, "bitten": 25, "sawDeath": 20}, "world": {"horde": 35, "boss": 50}}

# reacting wants: src -> key -> {want | night + day, chance, types}
REACT_WANTS = ("notAlone", "armUp", "boardUp", "safeSleep")
REACT_FROM = {
    "mood": {
        "grief": {"want": "notAlone", "chance": 80},
        "sawDeath": {"want": "notAlone", "chance": 40},
        "sawTurn": {"want": "notAlone", "chance": 30},
        "bitten": {"night": "safeSleep", "day": "medicine", "chance": 50},
        "nearDeath": {"night": "safeSleep", "day": "medicine", "chance": 50},
        "starving": {"want": "stockUp", "chance": 60},
    },
    "memory": {
        "stolen": {"want": "armUp", "chance": 50,
                   "types": {"fighter": 1.5, "protector": 1.5, "medic": 0.5, "coward": 0.7}},
        "raiders": {"want": "boardUp", "chance": 60},
    },
    "state": {"trapped": {"want": "boardUp", "chance": 40}},
    "world": {"nightAttack": {"want": "safeSleep", "chance": 50}, "horde": {"want": "boardUp", "chance": 20},
              "boss": {"want": "boardUp", "chance": 40}},
}


def _lua_round(x):
    """Lua's math.floor(x + 0.5)."""
    return math.floor(x + 0.5)


def _fears(rec):
    f = (rec or {}).get("fears")
    return f if isinstance(f, list) else []


def _has_earned(rec, tid):
    """ZNS.Earned.has: an earned trait (t), the scar (sc) or a lifestyle (l)."""
    e = (rec or {}).get("earned")
    if not isinstance(e, dict):
        return False
    sc = e.get("sc")
    if isinstance(sc, dict) and sc.get("id") == tid:
        return True
    return tid in (e.get("t") or []) or tid in (e.get("l") or [])


def earned_mult(rec, fid, earned_on=True):
    if not earned_on or not isinstance((rec or {}).get("earned"), dict):
        return 1.0
    m = 1.0
    for tid, t in FEAR_EARNED.items():
        if _has_earned(rec, tid):
            m *= t.get("all", 1) * t.get(fid, 1)
    return m


def taste_mult(rec, fid):
    ft = FEAR_TASTE.get(fid)
    taste = (rec or {}).get("taste")
    if ft is None or not isinstance(taste, dict):
        return 1.0
    m = 1.0
    for side in ("d", "l"):
        have = taste.get(side) or []
        for tid, x in (ft.get(side) or {}).items():
            if tid in have:
                m *= x
    return m


def immune(rec, fid, h):
    u = ((rec or {}).get("fearImm") or {}).get(fid)
    return isinstance(u, (int, float)) and h is not None and h < u


def fear_odds(rec, fid, chance, h=None, more=True, earned_on=True):
    """W.fearOdds: % that a row with `chance` grows fear `fid` now. more = the moreFears switch."""
    if fid not in FEARS:
        return 0
    brave = ((rec.get("traits") or {}).get("bravery", 50)) / 100
    pct = (chance if chance is not None else 50) * (1.5 - brave)
    if more:
        if immune(rec, fid, h):
            return 0
        pt = rec.get("ptype") or ""
        pct *= FEAR_TYPES.get(pt, 1) * FEARS[fid].get("types", {}).get(pt, 1)
        pct *= earned_mult(rec, fid, earned_on) * taste_mult(rec, fid)
        if fid in (rec.get("fearsB") or []):
            pct *= BEATEN_MULT
    pct = _lua_round(math.floor(pct * 10000 + 0.5) / 10000)
    return max(0, min(FEAR_MAX_PCT, pct))


def courage(rec, more=True):
    """W.personality "courage": -(courage per strength), at most COURAGE_MAX in all (0 = none)."""
    if not more:
        return 0
    c = 0
    for f in _fears(rec):
        d = FEARS.get(f.get("id"))
        if d and d.get("courage"):
            c += d["courage"] * (f.get("lv") or 1)
    return -min(c, COURAGE_MAX) if c > 0 else 0


def near_feared_place(rec, x, y):
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    for f in _fears(rec):
        fx, fy = f.get("x"), f.get("y")
        if fx is not None and fy is not None and (fx - x) ** 2 + (fy - y) ** 2 <= PLACE_R * PLACE_R:
            return f
    return None


def refuses(rec, kind, x=None, y=None, more=True):
    """W.refuses: the fear (strength 2+) that keeps it from a leisure kind, or None. Never survival."""
    if not more or kind is None:
        return None
    if kind == "place":
        f = near_feared_place(rec, x, y)
        return f if f is not None and (f.get("lv") or 1) >= 2 else None
    for f in _fears(rec):
        d = FEARS.get(f.get("id"))
        if d and kind in d.get("refuse", ()) and (f.get("lv") or 1) >= 2:
            return f
    return None


def place_words(pn):
    return pn[:PLACE_WORDS_MAX] if isinstance(pn, str) and pn else PLACE_ANY


def place_spots(rec):
    """W.placeSpots: the feared places as ctx.memPlaces entries (avoid = True), or None."""
    out = []
    for f in _fears(rec):
        if f.get("x") is None or f.get("y") is None:
            continue
        spot = {"k": "fear", "x": f["x"], "y": f["y"], "n": place_words(f.get("pn")), "avoid": True}
        if f.get("s") is not None:
            spot["h"] = f["s"]               # nil in Lua: no key at all
        out.append(spot)
    return out or None


def react_want(src, key, night=False):
    """The want a reacting row brings (before its dice), or None."""
    d = REACT_FROM.get(src, {}).get(key)
    if d is None:
        return None
    return d.get("want") or (d.get("night") if night else d.get("day"))


def react_odds(rec, src, key):
    d = REACT_FROM.get(src, {}).get(key)
    if d is None:
        return 0
    pct = _lua_round(d.get("chance", 50) * d.get("types", {}).get((rec or {}).get("ptype") or "", 1))
    return min(100, pct)


def fear_label(f):
    s = LABELS.get(f.get("id"), str(f.get("id")))
    return s.replace("{place}", place_words(f.get("pn"))) if "{place}" in s else s


def fear_words(rec):
    """Its fears in a few plain words for a prompt ("terrified of hordes (badly); scared of going back to the mall"),
    or None. Reads the record's fears or a story view's (ids, lv)."""
    fears = _fears(rec) or ((rec or {}).get("story") or {}).get("fears") or []
    parts = []
    for f in fears:
        if not isinstance(f, dict) or f.get("id") not in FEARS:
            continue
        w = fear_label(f)
        w = w[0].lower() + w[1:]
        if (f.get("lv") or 1) >= 3:
            w += " (badly)"
        parts.append(w)
    return "; ".join(parts) or None
