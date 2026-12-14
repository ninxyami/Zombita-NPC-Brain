"""The cast (12-12, "Brain cast"): the 30 written people of the roster, in the engine's talk and plans.

Lua's roster (server/ZNS/ZNS_Roster.lua) makes each cast member from a written design and sends only its cast id in
the snapshot (ZNS_Bridge.recLite: rec.cast = "c07"; never for an NPC staff adopted into a slot). The words live here,
in models/cast.json, written by docs/cast_src/make_cast.py from the same source as the mod's roster/*.txt: backstory,
what they lost, what they live by, their fear, life goal, kin, the hook people notice, their signature item and the
people they knew before.

A world may edit its own copy of the cast (ZNS_roster/ in Zomboid/Lua, or Zomboid/mod_storage/zombitanpcsystem on
game builds from the 12-14 patch on); the engine can't see that copy, so a design is
used only while the NPC's name still matches it (a renamed one talks from its plain persona instead).

The fallen (ZNS_Fallen): rec.abandoned = how many times it turned and nobody came to put its zombie down (it walked
back on its own), rec.turnRisk = 0..100 (the cast's written low / medium / high = 10 / 30 / 50, +10 per darkening).
Both only COLOUR its talk: bitter, slow to trust players, it brings it up. Nothing here makes it hostile.

Likes and dislikes (lane L2, 12-12): Lua sends rec.taste = {"l": [ids], "d": [ids]} (ZNS_Bridge.recLite, any NPC);
a cast member's written ones are also in cast.json "tastes". TASTE_WORDS mirrors shared/ZNS/ZNS_TasteData.lua's words
(python/tests/test_taste_1212.py checks they match). They only colour talk: what it enthuses about, what it grumbles
about. A dislike never stops it eating, running or fighting (decision 4).

The release pipeline (12-13): cast.json also carries each member's "signature" ({id, words}: the one thing only it
does; ZNS_CastSignature.lua plays it) and "family" ({id, role, with}: the household it arrived and lives with). Both
are words in its persona only.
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

# = ZNS_TasteData TD.MAX_LIKES / MAX_DISLIKES and every id's "w" (the words in a line)
TASTE_MAX_LIKES, TASTE_MAX_DISLIKES = 6, 3
TASTE_WORDS = {
    "f_canned": "canned food", "f_fresh": "fresh fruit and veg", "f_meat": "a good bit of meat", "f_fish": "fish",
    "f_spicy": "spicy food", "f_coffee": "a good cup of coffee", "f_hot": "a hot meal",
    "m_country": "country music", "m_rock": "loud rock music", "m_oldies": "the old songs", "m_jazz": "jazz",
    "m_talk": "talk radio and the news", "m_quiet": "peace and quiet",
    "w_rain": "the rain", "w_snow": "the snow", "w_sun": "sunny days", "w_storm": "storms", "w_fog": "the fog",
    "w_cold": "the cold", "w_heat": "the heat",
    "h_reading": "a good book", "h_coffee": "coffee on the porch", "h_guitar": "playing the guitar",
    "h_gardening": "working in the garden", "h_fishing": "fishing", "h_tinkering": "fixing things up",
    "h_window": "watching the street", "h_radio": "the radio", "h_diary": "writing things down",
    "n_music": "music", "n_food": "cooking", "n_cars": "cars", "n_oldDays": "the old days", "n_fishing": "fishing",
    "n_books": "books", "n_gardening": "gardening", "n_animals": "animals", "n_sports": "sports",
    "n_places": "places they've been",
    "p_night": "the night", "p_dark": "the dark", "p_river": "the river", "p_woods": "the woods",
    "p_home": "being home", "p_road": "the open road", "p_morning": "early mornings",
    "c_red": "red", "c_blue": "blue", "c_green": "green", "c_black": "black", "c_yellow": "yellow",
    "x_guns": "guns", "x_noise": "loud noise", "x_crowds": "crowds", "x_mess": "a mess", "x_blood": "the sight of blood",
    "i_food": "food", "i_snack": "sweets and snacks", "i_drink": "something to drink",
    "i_alcohol": "a drink, the strong kind", "i_smokes": "cigarettes", "i_medicine": "medicine", "i_weapon": "weapons",
    "i_ammo": "ammo", "i_tool": "tools", "i_book": "books", "i_fun": "games and little toys",
    "i_pretty": "jewelry and nice things", "i_hygiene": "soap and clean things", "i_electronics": "batteries and gadgets",
    "i_garden": "seeds and gardening", "i_clothing": "clothes",
}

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


def tastes_of(rec, path=None):
    """(likes, dislikes) as id lists: what Lua sent (rec.taste), else the cast design's, else ([], []). Unknown ids
    and anything past the caps are dropped."""
    likes, dislikes = [], []
    t = rec.get("taste") if isinstance(rec, dict) else None
    if isinstance(t, dict):
        likes, dislikes = t.get("l") or [], t.get("d") or []
    else:
        c = design(rec, path)
        ct = (c or {}).get("tastes") or {}
        likes, dislikes = ct.get("likes") or [], ct.get("dislikes") or []
    likes = [x for x in likes if isinstance(x, str) and x in TASTE_WORDS][:TASTE_MAX_LIKES]
    dislikes = [x for x in dislikes if isinstance(x, str) and x in TASTE_WORDS and x not in likes][:TASTE_MAX_DISLIKES]
    return likes, dislikes


# = ZNS_TasteData TD.LIKE_BOTH / DISLIKE_BOTH / CLASH (ZNS_Taste.pairScore without the trait match)
TASTE_LIKE_BOTH, TASTE_DISLIKE_BOTH, TASTE_CLASH = 2, 1, -2


def taste_pair(ra, rb, path=None):
    """How two NPCs' tastes fit: +2 per like they share, +1 per dislike they share, -2 per taste one likes and the
    other dislikes (the same number as Lua's ZNS_Taste.pairScore(ra, rb, 0)). 0 when either has no tastes."""
    la, da = tastes_of(ra, path)
    lb, db = tastes_of(rb, path)
    s = 0
    for x in la:
        if x in lb:
            s += TASTE_LIKE_BOTH
        if x in db:
            s += TASTE_CLASH
    for x in da:
        if x in db:
            s += TASTE_DISLIKE_BOTH
        if x in lb:
            s += TASTE_CLASH
    return s


def taste_lines(rec, path=None):
    """ "- you love: the rain, jazz" / "- you can't stand: crowds" prompt lines. [] = none."""
    likes, dislikes = tastes_of(rec, path)
    out = []
    if likes:
        out.append("- things you love: " + ", ".join(TASTE_WORDS[x] for x in likes))
    if dislikes:
        out.append("- things you can't stand: " + ", ".join(TASTE_WORDS[x] for x in dislikes))
    return out


def persona_lines(rec, path=None):
    """The design in the NPC's own terms, as "- ..." prompt lines (the free talk's "About you"). Without a design
    only its likes and dislikes (taste_lines); [] = neither."""
    c = design(rec, path)
    if c is None:
        return taste_lines(rec, path)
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
    sig = signature_words(c)
    hint = signature_hint(c)
    if sig and hint:
        # 12-14 (Ruth): a SECRET signature. Nin 12-13: players find it out through hints, missions and what they see,
        # so the persona keeps it from people the NPC doesn't trust and says only what others notice
        out.append("- your secret, the one thing only you do: " + sig + " (never tell it to someone you don't trust; "
                   "people find out from what you do)")
        out.append("- what people notice about you (as they tell it): " + hint)
    elif sig:
        out.append("- the one thing only you do (as people tell it): " + sig)
    fam = family_names(c, path)
    if fam:
        out.append("- you came here with your family and share a home with them: " + ", ".join(fam))
    ties = tie_lines(c, path)
    if ties:
        out.append("- people you knew before all this: " + "; ".join(ties))
    out.extend(taste_lines(rec, path))
    return out


def signature_words(c):
    """The member's one unique thing (cast pipeline 12-13, cast_data.py SIGNATURES; its act is ZNS_CastSignature.lua),
    in the design's own third-person words, or None."""
    s = c.get("signature") if isinstance(c, dict) else None
    if isinstance(s, dict) and isinstance(s.get("words"), str) and s["words"].strip():
        return s["words"].strip()
    return None


def signature_hint(c):
    """A secret signature's public hint (cast_data.py SIGNATURE_HINTS, 12-14), or None."""
    s = c.get("signature") if isinstance(c, dict) else None
    if isinstance(s, dict) and isinstance(s.get("hint"), str) and s["hint"].strip():
        return s["hint"].strip()
    return None


def family_names(c, path=None):
    """The names of the family it arrived with and lives with (cast pipeline 12-13, cast_data.py FAMILIES)."""
    f = c.get("family") if isinstance(c, dict) else None
    if not isinstance(f, dict):
        return []
    cast = load(path)["cast"]
    return [cast[m]["name"] for m in f.get("with") or [] if m in cast and cast[m].get("name")]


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
