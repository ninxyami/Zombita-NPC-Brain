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
    """One prompt line about the lasting feelings toward `who`, or None."""
    words = [CHAT_WORDS[f] for f in active(rel, now_h)[:3]]
    if not words:
        return None
    return "- how you feel about " + who + " after what happened: " + "; ".join(words)
