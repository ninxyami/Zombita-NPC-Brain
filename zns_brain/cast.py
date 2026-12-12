"""The cast (12-12, "Brain cast"): the 30 written people of the roster, in the engine's talk and plans.

Lua's roster (server/ZNS/ZNS_Roster.lua) makes each cast member from a written design and sends only its cast id in
the snapshot (ZNS_Bridge.recLite: rec.cast = "c07"; never for an NPC staff adopted into a slot). The words live here,
in models/cast.json, written by docs/cast_src/make_cast.py from the same source as the mod's roster/*.txt: backstory,
what they lost, what they live by, their fear, life goal, kin, the hook people notice, their signature item and the
people they knew before.

A world may edit its own copy of the cast (Zomboid/Lua/ZNS_roster/); the engine can't see that copy, so a design is
used only while the NPC's name still matches it (a renamed one talks from its plain persona instead).

The fallen (ZNS_Fallen): rec.abandoned = how many times it turned and nobody came to put its zombie down (it walked
back on its own), rec.turnRisk = 0..100 (the cast's written low / medium / high = 10 / 30 / 50, +10 per darkening).
Both only COLOUR its talk: bitter, slow to trust players, it brings it up. Nothing here makes it hostile.
"""

import json
import logging
import os
import re

from .priors import MODELS_DIR

log = logging.getLogger("zns_brain.cast")

CAST_FILE = os.path.join(MODELS_DIR, "cast.json")
RISK_WORDS = {"low": 10, "medium": 30, "high": 50}   # = ZNS_Fallen Fa.RISK_BASE
DARKEN_AT = 2                                        # = ZNS_Fallen Fa.DARKEN_AT: abandonments before it darkens
HARD_RISK = 50                                       # a turn risk this high: something in it has gone hard
BITTER_RISK = 60                                     # and this high (one darkening past "high"): bitter
GOAL_WORDS = {   # ZNS_WantsData life goals, in the cast member's own wish
    "safeHome": "a safe home you can lock up at night",
    "garden": "a garden that feeds you",
    "realFriend": "one real friend in all this",
    "countOn": "to be someone people can count on",
    "carRunning": "a car that runs, a way out if it comes to that",
    "fullPantry": "a full pantry, so you never go hungry again",
    "clearArea": "your neighbourhood cleared of the dead",
    "findFamily": "to find out what happened to {kin}",
}
NO_HARM = "You never threaten or attack anyone over it."

_cache = {"path": None, "data": None}


def load(path=None):
    """{"cast": {id: design}, "towns": {id: name}}; empty when the file is missing or bad (logged once)."""
    path = path or CAST_FILE
    if _cache["path"] == path and _cache["data"] is not None:
        return _cache["data"]
    data = {"cast": {}, "towns": {}}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        data["towns"] = dict(raw.get("towns") or {})
        for c in raw.get("cast") or []:
            if isinstance(c, dict) and isinstance(c.get("id"), str):
                data["cast"][c["id"]] = c
    except (OSError, ValueError, TypeError, AttributeError) as e:
        log.warning("cast: can't read %s (%s): cast members talk from their plain persona", path, e)
    _cache["path"], _cache["data"] = path, data
    return data


def design(rec, path=None):
    """The written design of this NPC, or None (not a cast member, an older mod, or a world that renamed it)."""
    if not isinstance(rec, dict):
        return None
    cid = rec.get("cast")
    if not isinstance(cid, str):
        return None
    c = load(path)["cast"].get(cid)
    if c is None:
        return None
    name = rec.get("name")
    if isinstance(name, str) and name.strip().lower() != str(c.get("name", "")).lower():
        return None
    return c


def yours(text):
    """The design's third-person words ("her daughter Lily") as the NPC's own ("your daughter Lily")."""
    t = str(text or "").strip()
    for w in ("her ", "his ", "their "):
        if t.lower().startswith(w):
            return "your " + t[len(w):]
    return t


def own_words(text):
    """ "a pencil tucked behind her ear" -> "a pencil tucked behind your ear" (her / his / their anywhere)."""
    return re.sub(r"\b(her|his|their)\b", "your", str(text or "").strip())


def goal_words(c):
    g = GOAL_WORDS.get(c.get("lifeGoal"))
    if g is None:
        return None
    return g.replace("{kin}", yours(c.get("kin")) or "your family")


def tie_lines(c, path=None):
    cast = load(path)["cast"]
    out = []
    for t in c.get("ties") or []:
        other = cast.get(t.get("with"))
        if other is None:
            continue
        sees = yours(t.get("sees"))
        out.append(other.get("name", "?") + (" (" + sees + ")" if sees else ""))
    return out


def risk_of(rec, c=None):
    """rec.turnRisk as a number: Lua's number when it sent one, else the design's word, else 0."""
    v = rec.get("turnRisk") if isinstance(rec, dict) else None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return max(0, min(100, v))
    if c is not None:
        return RISK_WORDS.get(c.get("turnRisk"), 0)
    return 0


def abandoned_of(rec):
    v = rec.get("abandoned") if isinstance(rec, dict) else None
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return int(v)
    return 0


def bitterness(rec, path=None):
    """0 none, 1 guarded (left once, or a hard edge), 2 bitter (left DARKEN_AT+ times, or turn risk BITTER_RISK+)."""
    c = design(rec, path)
    n, risk = abandoned_of(rec), risk_of(rec, c)
    if n >= DARKEN_AT or risk >= BITTER_RISK:
        return 2
    if n >= 1 or risk >= HARD_RISK:
        return 1
    return 0


def bitter_lines(rec, path=None):
    """How being left to walk as a zombie colours its talk (any NPC, cast or not). [] = it doesn't."""
    n = abandoned_of(rec)
    level = bitterness(rec, path)
    if level == 0:
        return []
    if n >= DARKEN_AT:
        return ["- you died and turned %d times, and every time nobody came to put your zombie down; you walked "
                "back on your own. You're bitter about it: slow to trust players, you doubt their promises, and it "
                "comes up when they talk about help or friendship. %s" % (n, NO_HARM)]
    if n == 1:
        return ["- once you died and turned, and nobody came to put your zombie down; you walked back on your own. "
                "It still stings, and you're guarded with players. %s" % NO_HARM]
    if level == 2:
        return ["- something in you has gone hard and cold since the dead started walking; you trust almost nobody "
                "and it shows. %s" % NO_HARM]
    return ["- something in you has gone hard since the dead started walking; you keep people at arm's length."]


def persona_lines(rec, path=None):
    """The design in the NPC's own terms, as "- ..." prompt lines (the free talk's "About you"). [] = no design."""
    c = design(rec, path)
    if c is None:
        return []
    out = []
    if c.get("job"):
        out.append("- before all this: " + str(c["job"]))
    town = load(path)["towns"].get(c.get("town"))
    if town:
        out.append("- your home town: " + town)
    if c.get("backstory"):
        out.append("- your story (as people tell it): " + str(c["backstory"]))
    if c.get("lost"):
        out.append("- who you lost: " + yours(c["lost"]))
    if c.get("values"):
        out.append("- what you live by: " + str(c["values"]))
    if c.get("fear"):
        out.append("- what you fear most: " + str(c["fear"]))
    g = goal_words(c)
    if g:
        out.append("- what you want most: " + g)
    if c.get("hook"):
        out.append("- what people say about you: " + str(c["hook"]))
    if c.get("item"):
        out.append("- people know you by " + own_words(c["item"]))
    ties = tie_lines(c, path)
    if ties:
        out.append("- people you knew before all this: " + "; ".join(ties))
    return out


def short_line(rec, path=None):
    """One sentence for the short prompts (a close call, a big choice): who it was, what it lives by, what it
    wants, and its bitterness. "" = nothing to add."""
    c = design(rec, path)
    bits = []
    if c is not None:
        if c.get("job"):
            bits.append("Before all this: " + str(c["job"]) + ".")
        if c.get("values"):
            bits.append("You live by: " + str(c["values"]) + ".")
        g = goal_words(c)
        if g:
            bits.append("What you want most: " + g + ".")
    n = abandoned_of(rec)
    if n >= 1:
        bits.append("Nobody came for you when you turned%s; you trust players less for it." %
                    (" (%d times)" % n if n > 1 else ""))
    return " ".join(bits)
