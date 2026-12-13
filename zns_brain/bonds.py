"""Relationships that fade and named feelings: the Python mirror of shared/ZNS/ZNS_BondData.lua.

Lua owns the numbers and the feelings (server/ZNS/ZNS_Bonds.lua runs the daily drift and writes rel.sn). Python reads
them: the chat prompt says how the NPC feels about the player ("they hurt you and you haven't let it go"), and the pure
functions below (fade_mult, drift, rules_for) match the Lua ones exactly, checked by python/tests/test_bonds.py against
the real Lua through lupa. Change both together.

rel.sn = [{"i": feeling id, "u": until game hour, "d": source}], at most MAX per person.
"""

import math

GRACE_DAYS = 2
MAX_DAYS = 7
FADE_ORDER = ("familiarity", "liking", "trust", "fear")
FADE = {
    "familiarity": {"up": 0.25, "down": 0},
    "liking": {"up": 0.8, "down": 0.4},
    "trust": {"up": 0.5, "down": 0.25},
    "fear": {"up": 1.5, "down": 0},
}
FRIEND_TRUST, FRIEND_LIKING = 25, 20
KNOWN_FAM, FRIEND_FAM = 8, 15
TYPE_FADE = {"protector": 0.5, "quiet": 0.6, "reserved": 0.7, "medic": 0.8, "survivor": 1, "coward": 1,
             "hoarder": 1, "scavenger": 1, "fighter": 0.9, "loner": 1.1, "grump": 1.1, "social": 1.25,
             "reckless": 1.3}
STRENGTH_SLOW = 250
PARTNER_FADE = 0.5

MAX = 4
FEELINGS = {
    "grateful": {"days": 20, "label": "Grateful", "good": True},
    "admires": {"days": 25, "label": "Admires you", "good": True},
    "lifeTrust": {"days": 60, "label": "Trusts you with their life", "good": True},
    "closeBond": {"days": 30, "label": "Close bond", "good": True},
    "owesYou": {"days": 10, "label": "Owes you", "good": True},
    "misses": {"days": 30, "label": "Misses you", "good": True},
    "wary": {"days": 3, "label": "Wary of you", "good": False},
    "hurt": {"days": 7, "label": "Hurt", "good": False},
    "resents": {"days": 15, "label": "Resents you", "good": False},
    "betrayed": {"days": 45, "label": "Betrayed", "good": False},
}
ORDER = ("betrayed", "resents", "hurt", "lifeTrust", "grateful", "owesYou", "admires", "closeBond", "misses", "wary")

# deed -> [(feeling, {friend, minTrust, maxLiking, rep, days})], same as BD.FROM_DEED
FROM_DEED = {
    "savedLife": [("grateful", {"rep": "admires"}), ("lifeTrust", {"minTrust": 35})],
    "rescued": [("grateful", {"rep": "admires"}), ("lifeTrust", {"minTrust": 35})],
    "treatWounds": [("grateful", {"rep": "admires"})],
    "savedFromZombie": [("grateful", {"rep": "admires"})],
    "broughtBack": [("grateful", {"rep": "admires"}), ("lifeTrust", {"minTrust": 35})],   # ZNS_Fallen 12-12
    "sheltered": [("grateful", {"rep": "admires"})],
    "foundFriend": [("grateful", {})], "helpedUp": [("grateful", {})], "reqDone": [("grateful", {})],
    "toldAboutFriend": [("grateful", {})],
    "giftMedicine": [("grateful", {"days": 8})], "fedAtDoor": [("grateful", {"days": 8})],
    "taughtThem": [("admires", {})],
    "comforted": [("grateful", {"days": 6})], "sharedFood": [("grateful", {"days": 6})],
    "leftOutside": [("hurt", {"rep": "resents"})], "turnedAway": [("hurt", {"rep": "resents"})],
    "pretendedAway": [("hurt", {})], "compLeftBehind": [("hurt", {})], "compForgotten": [("hurt", {})],
    "dateLeft": [("hurt", {})], "roommateLeft": [("hurt", {})],
    "brokeUp": [("hurt", {"days": 14})], "reqFailed": [("hurt", {"days": 4})],
    "shoved": [("hurt", {"friend": True, "days": 3}), ("wary", {"friend": False})],
    "hit": [("hurt", {"friend": True, "rep": "resents"}), ("resents", {"friend": False})],
    "knockedDown": [("betrayed", {"friend": True}), ("resents", {"friend": False})],
    "sawKill": [("betrayed", {"friend": True}), ("wary", {"friend": False, "days": 10})],
    "hurtPet": [("resents", {})], "killedPet": [("betrayed", {})], "twoTiming": [("betrayed", {})],
    "stoleFromThem": [("betrayed", {"friend": True}), ("resents", {"friend": False})],
    "argued": [("resents", {"maxLiking": -20, "days": 6})],
    "warnedAbout": [("wary", {"days": 3})],          # lane L3: an enemy warned them about you
}

# how the chat prompt says each feeling (the NPC talking about the player)
CHAT_WORDS = {
    "grateful": "you're grateful to them",
    "admires": "you look up to them",
    "lifeTrust": "you'd trust them with your life",
    "closeBond": "you two are close",
    "owesYou": "you feel you owe them",
    "misses": "you've missed them; they've been away",
    "wary": "you're wary of them since you met",
    "hurt": "they hurt you and you haven't let it go",
    "resents": "you resent them",
    "betrayed": "you feel betrayed by them",
}


def round2(v):
    return math.floor(v * 100 + 0.5) / 100


def fade_mult(ptype, rel, bonded):
    """BD.fadeMult: personality type, how strong the bond is, a close bond halves it."""
    m = TYPE_FADE.get(ptype or "", 1)
    strength = abs(rel.get("liking") or 0) + abs(rel.get("trust") or 0) + max(0, rel.get("familiarity") or 0)
    m = m * (1 - min(0.6, strength / STRENGTH_SLOW))
    if bonded:
        m = m * 0.5
    return math.floor(m * 1000 + 0.5) / 1000


def rest(rel, field):
    """BD.rest: a friend stays a friend, someone known stays known."""
    friend = (rel.get("trust") or 0) >= FRIEND_TRUST and (rel.get("liking") or 0) >= FRIEND_LIKING
    v = rel.get(field) or 0
    if field == "liking":
        return FRIEND_LIKING if friend else 0
    if field == "trust":
        return FRIEND_TRUST if friend else 0
    if field == "familiarity":
        if friend and v >= FRIEND_FAM:
            return FRIEND_FAM
        if v >= KNOWN_FAM:
            return KNOWN_FAM
        return 0
    return 0


def drift(rel, days, mult, grudge=False):
    """BD.drift: ({field: delta}, total moved). Pure."""
    moves, total = {}, 0
    if days <= 0 or mult <= 0:
        return moves, 0
    for f in FADE_ORDER:
        spec = FADE[f]
        v = rel.get(f) or 0
        nv = v
        if v > 0:
            r = rest(rel, f)
            if v > r:
                nv = max(r, v - spec["up"] * days * mult)
        elif v < 0 and not (grudge and f in ("liking", "trust")):
            nv = min(0, v + spec["down"] * days * mult)
        nv = round2(nv)
        if nv != v:
            moves[f] = round2(nv - v)
            total = total + abs(nv - v)
    return moves, round2(total)


def rules_for(name, was, rel, has):
    """BD.rulesFor: [(feeling, days)] deed `name` makes; was = "friend" or not, has = set of running feelings."""
    out = []
    friend = was == "friend"
    for fid, rule in FROM_DEED.get(name or "", []):
        ok_friend = rule.get("friend") is None or rule["friend"] == friend
        ok_trust = rule.get("minTrust") is None or (rel.get("trust") or 0) >= rule["minTrust"]
        ok_liking = rule.get("maxLiking") is None or (rel.get("liking") or 0) <= rule["maxLiking"]
        if ok_friend and ok_trust and ok_liking:
            out.append((fid, rule.get("days") or FEELINGS[fid]["days"]))
            if rule.get("rep") and fid in has:
                out.append((rule["rep"], FEELINGS[rule["rep"]]["days"]))
    return out


def active(rel, now_h):
    """Running feelings in ORDER (strongest first): [feeling id]."""
    sn = (rel or {}).get("sn") or []
    if isinstance(sn, dict):            # a Lua array that came through as a dict
        sn = [sn[k] for k in sorted(sn)]
    running = {e.get("i") for e in sn if isinstance(e, dict) and (e.get("u") or 0) > now_h}
    return [f for f in ORDER if f in running]


def chat_line(rel, now_h, who):
    """The prompt lines about the lasting feelings toward `who` and (lane L3) the lasting labels, or None."""
    out = []
    words = [CHAT_WORDS[f] for f in active(rel, now_h)[:3]]
    if words:
        out.append("- how you feel about " + who + " after what happened: " + "; ".join(words))
    lab = label_chat_line(rel, who)
    if lab:
        out.append(lab)
    return "\n".join(out) if out else None


# ------------------------------------------------------------------ bands and lasting labels (lane L3, 12-12)
# The mirror of the "bands" and "lasting labels and family" sections of ZNS_BondData.lua. rel["lb"] = [label ids]
# (at most LABEL_MAX), rel["kd"] = the kin dynamic (c / b / p / e). Pure functions match the Lua ones exactly
# (python/tests/test_bonds.py runs both).

BAND = {"friendTrust": FRIEND_TRUST, "friendLiking": FRIEND_LIKING, "closeLiking": 55, "knownFam": KNOWN_FAM,
        "badLiking": -20, "badTrust": -25}
TALK_BAND = {"partner": "friend", "bestFriend": "friend", "close": "friend", "friend": "friend", "known": "known",
             "stranger": "stranger", "disliked": "disliked", "enemy": "disliked"}
SOCIAL_BAND = {"partner": "partner", "bestFriend": "close", "close": "close", "friend": "friend", "known": "known",
               "stranger": "stranger", "disliked": "rival", "enemy": "rival"}

LABEL_MAX = 3
LABELS = {
    "sib": {"kin": True, "rank": 1, "w": {"f": "sister", "m": "brother", "x": "sibling"}, "you": ""},
    "par": {"kin": True, "rank": 1, "w": {"f": "mother", "m": "father", "x": "parent"}, "you": ""},
    "kid": {"kin": True, "rank": 1, "w": {"f": "daughter", "m": "son", "x": "child"}, "you": ""},
    "cou": {"kin": True, "rank": 1, "w": {"f": "cousin", "m": "cousin", "x": "cousin"}, "you": ""},
    "aun": {"kin": True, "rank": 1, "w": {"f": "aunt", "m": "uncle", "x": "relative"}, "you": ""},
    "nep": {"kin": True, "rank": 1, "w": {"f": "niece", "m": "nephew", "x": "relative"}, "you": ""},
    "god": {"kin": True, "rank": 1, "w": {"f": "godmother", "m": "godfather", "x": "godparent"}, "you": ""},
    "gch": {"kin": True, "rank": 1, "w": {"f": "goddaughter", "m": "godson", "x": "godchild"}, "you": ""},
    "bf": {"rank": 2, "w": {"x": "best friend"}, "you": "Best friends"},
    "en": {"rank": 2, "w": {"x": "enemy"}, "you": "Sees you as an enemy"},
    "ex": {"rank": 2, "w": {"x": "ex"}, "you": "You used to be together"},
    "life": {"rank": 3, "my": False, "w": {"f": "the woman who saved my life", "m": "the man who saved my life",
                                           "x": "the one who saved my life"}, "you": "You saved their life"},
    "men": {"rank": 4, "w": {"f": "teacher", "m": "teacher", "x": "teacher"}, "you": "You taught them"},
    "stu": {"rank": 4, "w": {"f": "student", "m": "student", "x": "student"}, "you": "They learned from you"},
    "old": {"rank": 5, "w": {"x": "old friend"}, "cold": "someone from before", "you": "Knew you from before"},
    "nb": {"rank": 5, "w": {"x": "old neighbour"}, "you": "Your old neighbour"},
}
LABEL_ORDER = ("par", "kid", "sib", "aun", "nep", "god", "gch", "cou", "bf", "en", "ex", "life", "men", "stu",
               "old", "nb")
LABEL_CANCELS = {"bf": ("en",), "en": ("bf",)}
ELDER = {"kid", "nep", "gch"}

TIE_LABELS = {
    "sisters": ("sib", "sib"), "brothers": ("sib", "sib"), "siblings": ("sib", "sib"),
    "cousins": ("cou", "cou"),
    "parent": ("kid", "par"),
    "aunt": ("nep", "aun"), "uncle": ("nep", "aun"),
    "godfather": ("gch", "god"), "godmother": ("gch", "god"),
    "teacher": ("stu", "men"), "mentor": ("stu", "men"),
    "exes": ("ex", "ex"),
    "best_friends": ("bf", "bf"),
    "grudge": ("en", "en"),
    "old_friends": ("old", "old"), "radio_friends": ("old", "old"), "youth_group": ("old", "old"),
    "church": ("old", "old"), "library": ("old", "old"), "work": ("old", "old"), "business": ("old", "old"),
    "trade": ("old", "old"), "arrest": ("old", "old"), "rivals": ("old", "old"), "dislike": ("old", "old"),
    "debt": ("old", "old"), "complicated": ("old", "old"),
    "pastor": ("old", "old"),
    "neighbours": ("nb", "nb"),
}

LABEL_DEED = {"savedLife": "life", "rescued": "life", "broughtBack": "life", "bestFriends": "bf", "brokeUp": "ex"}
LABEL_COUNT = {"lesson": {"f": "lg", "n": 3, "id": "stu"}, "taughtThem": {"f": "lt", "n": 3, "id": "men"}}
ENEMY = {"liking": -50, "trust": -40}
ENEMY_FELT = {"liking": -35, "trust": -25}
ENEMY_GONE = {"liking": -10, "trust": -10}

KIN = {"c": "close", "b": "always bickering", "p": "protective", "e": "estranged"}
KIN_BAD = {"argued", "shoved", "hit", "knockedDown", "stoleFromThem", "answerRude", "pestered"}
KIN_HEAVY = {"hit", "knockedDown", "stoleFromThem"}
KIN_GOOD = {"comforted", "sharedFood", "savedFromZombie", "savedLife", "rescued", "treatWounds", "helpedUp",
            "giftFood", "broughtBack", "apologized", "visited"}
KIN_CLOSE = {"liking": 60, "trust": 50}
KIN_MEND = {"liking": 50, "trust": 40}
KIN_COOL = 30
KIN_COLD = -20
KIN_WARM = 10
KIN_ARGUE = 35

SOUR_DAYS = 3
SOUR_TYPE = {"quiet": 2, "protector": 1.5, "medic": 1.5, "social": 1.25, "grump": 0.67, "loner": 0.8,
             "reckless": 0.8}

NEAR_GAP_H = 6
NEAR = (
    {"label": "en", "mood": "nearEnemy"},
    {"feel": "betrayed", "mood": "nearBetrayer"},
    {"feel": "resents", "mood": "nearResented"},
    {"kd": "e", "mood": "nearEstranged"},
    {"label": "bf", "mood": "nearBestFriend"},
    {"label": "life", "mood": "nearLifesaver"},
    {"feel": "lifeTrust", "mood": "nearLifesaver"},
    {"kd": "c", "mood": "nearFamily"},
    {"kd": "p", "mood": "nearFamily"},
    {"feel": "closeBond", "mood": "nearClose"},
)

WARN_MAX = 2
BEST_AT = {"liking": 70, "trust": 60, "familiarity": 50}
BEST_MAX = 2
BEST_NPC_CHANCE = 10


def _n(rel, k):
    return (rel or {}).get(k) or 0


def labels_of(rel):
    """rel["lb"] as a list (a Lua array may come through as a dict)."""
    lb = (rel or {}).get("lb") if isinstance(rel, dict) else None
    if isinstance(lb, dict):
        lb = [lb[k] for k in sorted(lb)]
    return list(lb) if isinstance(lb, (list, tuple)) else []


def has_label(rel, lid):
    return lid in labels_of(rel)


def band(rel, partner=False, enemy=False, labels=True):
    """BD.band: partner / enemy / disliked / bestFriend / close / friend / known / stranger."""
    if partner:
        return "partner"
    if not isinstance(rel, dict):
        return "stranger"
    liking, trust = _n(rel, "liking"), _n(rel, "trust")
    if labels and enemy and has_label(rel, "en"):
        return "enemy"
    if liking <= BAND["badLiking"] or trust <= BAND["badTrust"]:
        return "disliked"
    if trust >= BAND["friendTrust"] and liking >= BAND["friendLiking"]:
        if labels and has_label(rel, "bf"):
            return "bestFriend"
        if liking >= BAND["closeLiking"]:
            return "close"
        return "friend"
    if _n(rel, "familiarity") >= BAND["knownFam"]:
        return "known"
    return "stranger"


def is_kin(lid):
    return bool(LABELS.get(lid or "", {}).get("kin"))


def kin_label(rel):
    for lid in labels_of(rel):
        if is_kin(lid):
            return lid
    return None


def label_add(lb, lid):
    """BD.labelAdd: (list, in_list). Changes lb in place."""
    lab = LABELS.get(lid or "")
    if lab is None or not isinstance(lb, list):
        return lb, False
    if lid in lb:
        return lb, True
    for c in LABEL_CANCELS.get(lid, ()):
        while c in lb:
            lb.remove(c)
    if len(lb) >= LABEL_MAX:
        worst, at = 0, None
        for i, x in enumerate(lb):
            w = LABELS.get(x)
            rank = w["rank"] if (w is not None and not w.get("kin")) else 0
            if w is None:
                rank = 99
            if rank >= worst and rank > 0:
                worst, at = rank, i
        if at is None or worst <= lab["rank"]:
            return lb, False
        del lb[at]
    lb.append(lid)
    return lb, True


def label_drop(lb, lid):
    if not isinstance(lb, list) or lid not in lb:
        return False
    for i in range(len(lb) - 1, -1, -1):
        if lb[i] == lid:
            del lb[i]
            return True
    return False


def label_word(lid, sex=None, cold=False):
    """BD.labelWord: "my sister", "the man who saved my life", "someone from before"."""
    lab = LABELS.get(lid or "")
    if lab is None:
        return None
    if cold and lab.get("cold"):
        return lab["cold"]
    w = lab["w"].get(sex or "x") or lab["w"].get("x") or lab["w"].get("f")
    if lab.get("my") is False:
        return w
    return "my " + w


def tie_label(kind, side):
    t = TIE_LABELS.get(kind or "")
    return t[side - 1] if t else None


def is_enemy(rel, has=()):
    liking, trust = _n(rel, "liking"), _n(rel, "trust")
    if liking <= ENEMY["liking"] and trust <= ENEMY["trust"]:
        return True
    has = set(has or ())
    return ("betrayed" in has or "resents" in has) and liking <= ENEMY_FELT["liking"] and trust <= ENEMY_FELT["trust"]


def look_labels(rel, has=()):
    """BD.lookLabels: {"add": [...], "drop": [...]}."""
    out = {"add": [], "drop": []}
    has = set(has or ())
    en = has_label(rel, "en")
    if not en and is_enemy(rel, has):
        out["add"].append("en")
    if en and _n(rel, "liking") > ENEMY_GONE["liking"] and _n(rel, "trust") > ENEMY_GONE["trust"]:
        out["drop"].append("en")
    if has_label(rel, "bf") and ("betrayed" in has or _n(rel, "liking") <= BAND["badLiking"]
                                 or _n(rel, "trust") <= BAND["badTrust"]):
        out["drop"].append("bf")
    return out


def labels_for(name, rel, has=(), counts=None):
    """BD.labelsFor: the label changes a deed makes."""
    out = look_labels(rel, has)
    lid = LABEL_DEED.get(name or "")
    if lid is not None and not (lid == "bf" and has_label(rel, "en")):
        out["add"].append(lid)
    c = LABEL_COUNT.get(name or "")
    if c is not None and counts is not None and (counts.get(c["f"]) or 0) >= c["n"]:
        out["add"].append(c["id"])
    return out


def kin_seed(lid, rel):
    if not is_kin(lid):
        return None
    liking, trust = _n(rel, "liking"), _n(rel, "trust")
    if liking <= -10:
        return "e"
    if lid in ELDER and liking >= 30:
        return "p"
    if liking >= KIN_CLOSE["liking"] and trust >= KIN_CLOSE["trust"]:
        return "c"
    return "b"


def kin_step(kd, name, rel, elder=False):
    if kd is None:
        return None
    liking, trust = _n(rel, "liking"), _n(rel, "trust")
    if (name or "") in KIN_BAD:
        if kd == "c":
            return "b"
        if kd == "p" and name in KIN_HEAVY:
            return "b"
        if kd == "b" and liking < KIN_WARM:
            return "e"
        return kd
    if (name or "") in KIN_GOOD:
        if kd == "e" and liking >= 0:
            return "b"
        if kd == "b" and liking >= KIN_MEND["liking"] and trust >= KIN_MEND["trust"]:
            return "p" if elder else "c"
    return kd


def kin_settle(kd, rel, has=(), elder=False):
    if kd is None:
        return None
    has = set(has or ())
    liking, trust = _n(rel, "liking"), _n(rel, "trust")
    if "betrayed" in has or "resents" in has or liking <= KIN_COLD:
        return "e"
    if kd == "e":
        return "b" if liking >= KIN_WARM else "e"
    if kd == "c" and liking < KIN_COOL:
        return "b"
    if kd == "p" and liking < KIN_WARM:
        return "b"
    if kd == "b" and liking >= KIN_CLOSE["liking"] and trust >= KIN_CLOSE["trust"]:
        return "p" if elder else "c"
    return kd


def sours(e, h, ptype=None, mult=None):
    """BD.sours: a hurt with no apology and no kindness since, SOUR_DAYS old, turns into resentment."""
    if not isinstance(e, dict) or e.get("i") != "hurt" or e.get("a") is not None or e.get("k") is not None \
            or e.get("s") is None:
        return False
    if (e.get("u") or 0) <= h:
        return False
    m = mult if mult is not None else SOUR_TYPE.get(ptype or "", 1)
    return h - e["s"] >= SOUR_DAYS * 24 * m


def is_kind(d):
    return isinstance(d, dict) and ((d.get("liking") or 0) > 0 or (d.get("trust") or 0) > 0)


def near_mood(rel, has=()):
    has = set(has or ())
    for n in NEAR:
        if (n.get("label") and has_label(rel, n["label"])) or (n.get("feel") and n["feel"] in has) or \
                (n.get("kd") and (rel or {}).get("kd") == n["kd"] and kin_label(rel) is not None):
            return n["mood"]
    return None


def best_answer(rel, has=(), n=0, most=None):
    """BD.bestAnswer: yes / already / full / notYet / no."""
    has = set(has or ())
    if has_label(rel, "bf"):
        return "already"
    if has_label(rel, "en") or "betrayed" in has or "resents" in has or "hurt" in has:
        return "no"
    if _n(rel, "liking") < BEST_AT["liking"] or _n(rel, "trust") < BEST_AT["trust"] or \
            _n(rel, "familiarity") < BEST_AT["familiarity"]:
        return "notYet"
    if (n or 0) >= (most if most is not None else BEST_MAX):
        return "full"
    return "yes"


# how the chat prompt says a label (the NPC talking about the player)
LABEL_CHAT = {
    "bf": "they are your best friend",
    "en": "you see them as your enemy and you won't help them",
    "ex": "you used to be together",
    "life": "they saved your life",
    "men": "they taught you things",
    "stu": "you taught them things",
    "old": "you knew them before all this",
    "nb": "they were your neighbour before all this",
}


def label_chat_line(rel, who, sex=None):
    """One prompt line about lasting labels toward `who` (kin words for NPCs), or None."""
    words = []
    for lid in LABEL_ORDER:
        if not has_label(rel, lid):
            continue
        if is_kin(lid):
            w = who + " is your " + LABELS[lid]["w"].get(sex or "x", LABELS[lid]["w"]["x"])
            kd = (rel or {}).get("kd")
            if kd in KIN:
                w += " (" + KIN[kd] + ")"
            words.append(w)
        elif lid in LABEL_CHAT:
            words.append(LABEL_CHAT[lid])
    if not words:
        return None
    return "- what " + who + " is to you, whatever the day brings: " + "; ".join(words[:3])


# ------------------------------------------------------------------ the cast: starting values by cast id (BD.CAST)
# From each bio (docs/LANE_L3_2026-12-12.md "Cast"). sour = x SOUR_DAYS, best = best friends kept, warn = friends
# warned about an enemy per day, kd = {other cast: kin dynamic}, lb = {other cast: label held}.
CAST = {
    "c01": {"sour": 1, "kd": {"c14": "p"}},
    "c02": {"sour": 0.5, "best": 1, "lb": {"c17": "en"}},
    "c03": {"sour": 1},
    "c04": {"sour": 0.5, "best": 1, "lb": {"c27": "en"}},
    "c05": {"sour": 1.25},
    "c06": {"sour": 1.5, "kd": {"c02": "b"}},
    "c07": {"sour": 1.5, "best": 2},
    "c08": {"sour": 1.5, "warn": 1},
    "c09": {"best": 1, "warn": 0},
    "c10": {"kd": {"c25": "p"}},
    "c11": {"sour": 1.5},
    "c12": {"sour": 0.67, "warn": 3, "kd": {"c28": "p"}},
    "c13": {"sour": 1.25, "warn": 1},
    "c14": {"sour": 2, "best": 1, "warn": 0, "kd": {"c01": "c"}},
    "c15": {"kd": {"c18": "c"}},
    "c16": {"sour": 0.8, "lb": {"c21": "old"}},
    "c17": {"sour": 0.8, "best": 1, "lb": {"c02": "old"}},
    "c18": {"sour": 1.5, "kd": {"c15": "c"}},
    "c19": {},
    "c20": {"sour": 2, "best": 1, "warn": 0},
    "c21": {"sour": 0.67, "best": 2, "warn": 4, "lb": {"c16": "en"}},
    "c22": {"sour": 1.5},
    "c23": {"best": 1, "warn": 0},
    "c24": {"sour": 1},
    "c25": {"sour": 1.5, "kd": {"c10": "c"}},
    "c26": {"sour": 1},
    "c27": {"sour": 0.67, "warn": 1},
    "c28": {"sour": 1.5, "kd": {"c12": "c"}},
    "c29": {},
    "c30": {"sour": 2.5, "warn": 0},
}


def sour_mult(cast_id=None, ptype=None):
    c = CAST.get(cast_id or "")
    if c is not None and c.get("sour") is not None:
        return c["sour"]
    return SOUR_TYPE.get(ptype or "", 1)


def best_max(cast_id=None):
    c = CAST.get(cast_id or "")
    return c["best"] if c is not None and c.get("best") is not None else BEST_MAX


def warn_max(cast_id=None):
    c = CAST.get(cast_id or "")
    return c["warn"] if c is not None and c.get("warn") is not None else WARN_MAX


def cast_tie_label(cast_id, other_cast, kind, side):
    c = CAST.get(cast_id or "") or {}
    lb = c.get("lb") or {}
    if (other_cast or "") in lb:
        return lb[other_cast]
    return tie_label(kind, side)


def cast_kin_seed(cast_id, other_cast, lid, rel):
    if not is_kin(lid):
        return None
    c = CAST.get(cast_id or "") or {}
    kd = c.get("kd") or {}
    if (other_cast or "") in kd:
        return kd[other_cast]
    return kin_seed(lid, rel)
