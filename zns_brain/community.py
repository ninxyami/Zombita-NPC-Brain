"""Answers to F8's community questions (ZNS_Communities, events kind "community", text "ask:<kind> n=<n> x=<about>
<facts k=v ...>", npc = the community id). The engine answers every one at once through a `call` (fn "community"),
so nothing waits; while it runs it says so in its heartbeat (hb.decide = ["community"]) and Lua holds its questions.

The rules are F8's own (shared/ZNS/ZNS_CommunityRules.lua CR.DECIDE, mirrored here with its numbers), so with nothing
to add the town decides as it would without the engine. What the engine adds is what the members themselves think of
the person (mind.py opinions: what they saw, were told, promises kept or broken, a kill they know of): a player most
of the members trust gets in even below the trust number, one they distrust doesn't, a killer they know of never.
"""

import logging
import math

log = logging.getLogger("zns_brain.community")

# = shared/ZNS/ZNS_CommunityData.lua
MAX_MEMBERS = 16
SPLIT_LIKING = -10
MERGE_LIKING = 10
MERGE_LINKS = 2
JOIN_TRUST = 25
HARM_OUT = 3
ROLE_FIT = 20
STORE_FOOD_EACH = 2
TRUSTED = 0.25          # the members' mean opinion (mind.py, -1..1) that lets someone in or lead
DISTRUSTED = -0.15      # and the one that keeps them out


def facts_of(text):
    """'ask:join n=4 x= links=2 player=true trust=31' -> (kind, n, x, facts)."""
    parts = str(text or "").split()
    if not parts or not parts[0].startswith("ask:"):
        return None
    kind = parts[0][4:]
    f = {}
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        if v in ("true", "false"):
            f[k] = v == "true"
        else:
            try:
                f[k] = float(v) if "." in v else int(v)
            except ValueError:
                try:
                    num = float(v)          # "inf", "nan", "1e3": a number only when it is a finite one
                    f[k] = num if math.isfinite(num) else None
                except ValueError:
                    f[k] = v
    n = f.pop("n", None)
    x = f.pop("x", None)
    return kind, n, x, f


def focus_for(f):
    if (f.get("raided") or 0) > 0 or (f.get("lost") or 0) > 0 or (f.get("danger") or 0) >= 2:
        return "defences"
    if (f.get("food") or 0) < (f.get("members") or 1) * STORE_FOOD_EACH:
        return "food"
    if (f.get("danger") or 0) >= 1:
        return "defences"
    return "comfort"


def rule_for(f):
    if (f.get("thefts") or 0) >= 2:
        return "members"
    if (f.get("hungry") or 0) * 2 > (f.get("members") or 1):
        return "need"
    if (f.get("members") or 0) >= 8 and (f.get("cohesion") or 0) >= 65:
        return "open"
    return "fair"


def lua_rule(kind, f):
    """F8's CR.DECIDE, line for line: (yes, why, pick)."""
    if kind == "join":
        if f.get("player"):
            t = f.get("trust")
            if t is not None and t < JOIN_TRUST * (f.get("mult") or 1):
                return False, "trust", None
            return True, "trusted", None
        if (f.get("size") or 0) >= MAX_MEMBERS:
            return False, "full", None
        if f.get("rivalOfLeader"):
            return False, "rival", None
        need = 1 if (f.get("size") or 0) <= 3 else 2
        return ((f.get("links") or 0) >= need, "gets along" if (f.get("links") or 0) >= need else "few friends", None)
    if kind == "leave":
        if f.get("moved") or f.get("hostile"):
            return True, "moved" if f.get("moved") else "hostile", None
        if (f.get("links") or 0) == 0 and (f.get("liking") or 0) < 0:
            return True, "unhappy", None
        return False, "stays", None
    if kind == "split":
        if (f.get("grudges") or 0) > 0:
            return True, "betrayal", None
        if f.get("liking") is not None and f["liking"] < SPLIT_LIKING:
            return True, "apart", None
        return False, "together", None
    if kind == "merge":
        if (f.get("size") or 0) > MAX_MEMBERS:
            return False, "too big", None
        if f.get("fading"):
            return True, "fading", None
        if (f.get("links") or 0) >= MERGE_LINKS and (f.get("liking") or 0) >= MERGE_LIKING:
            return True, "friends", None
        return False, "apart", None
    if kind == "lead":
        if f.get("npcLeaderLove") is not None and f.get("trust") is not None and \
                f["npcLeaderLove"] > f["trust"] + 20:
            return False, "loyal", None
        return True, "trusted", None
    if kind == "role":
        if f.get("hasRole"):
            return False, "busy", None
        return ((f.get("fit") or 0) >= ROLE_FIT, "fits" if (f.get("fit") or 0) >= ROLE_FIT else "unfit", None)
    if kind == "build":
        p = focus_for(f)
        return True, p, p
    if kind == "rule":
        p = rule_for(f)
        return True, p, p
    if kind == "expel":
        if (f.get("killed") or 0) > 0 or (f.get("harm") or 0) >= HARM_OUT:
            return True, "harm", None
        return False, "forgiven", None
    return False, "unknown", None


class Community:
    def __init__(self, mind):
        self.mind = mind

    def members(self, cid, snaps):
        return [(npc, s[0]) for npc, s in snaps.items() if s[0].get("comm") == cid and s[0].get("alive") is not False]

    def members_think(self, cid, who, snaps, gt):
        """(mean opinion -1..1, how many know them, a kill they know of) over the members who know this person."""
        total, n, killer = 0.0, 0, False
        for npc, rec in self.members(cid, snaps):
            t, sure, why = self.mind.opinion(npc, who, gt, rec)
            if why == "killed someone":
                killer = True
            if sure > 0:
                total, n = total + t, n + 1
        return (total / n if n else None), n, killer

    def answer(self, cid, text, who, snaps, gt):
        """The answer for F8's Cm.fromEngine: { c, n, yes, why, pick? }, or None (not a question)."""
        q = facts_of(text)
        if q is None or q[1] is None:
            return None
        kind, n, x, f = q
        yes, why, pick = lua_rule(kind, f)
        if who and kind in ("join", "lead", "expel"):
            mean, knowers, killer = self.members_think(cid, who, snaps, gt)
            if killer and kind in ("join", "lead"):
                yes, why = False, "a killer"
            elif killer and kind == "expel":
                yes, why = True, "a killer"
            elif mean is not None and kind in ("join", "lead"):
                if mean >= TRUSTED and not yes and why == "trust":
                    yes, why = True, "known well"
                elif mean <= DISTRUSTED:
                    yes, why = False, "bad blood"
            elif mean is not None and kind == "expel" and mean >= TRUSTED and (f.get("killed") or 0) == 0:
                yes, why = False, "forgiven"
        ans = {"c": cid, "n": n, "yes": bool(yes), "why": why[:32]}
        if pick:
            ans["pick"] = pick
        log.info("community %s: %s %s -> %s (%s)", cid, kind, who or "", "yes" if yes else "no", why)
        return ans


# ------------------------------------------------------------------ groups from the people in them (loyalty, 11-27)
# docs/LOYALTY_2026-11-27.md. Once a game day ZNS_Bonds pulls a group's number toward the average bond of its people
# (sandbox factionBonds) and asks the engine too: "ask:fac v=<avg> n=<bonds> cur=<now> p=<member:other,...>" (another
# group: npc = this group, who = the other) or "ask:facp ... p=<member,...>" (a player: who = the player). The engine's
# target, used the next day, adds what only it remembers between those people; with nothing to add it says nothing
# and Lua's own average stands.
FAC_GRUDGE = -15         # a pair where one remembers a grudge against the other (relations.Loyalty.remembered)
FAC_GRATEFUL = 10        # ... or gratitude
FAC_HEARD = 40           # x what one saw and heard of the other (-1..1, relations.Loyalty.heard)
FAC_BLEND = 0.5          # facp: Lua's bond average against the members' opinion of the player (mind.py)
FAC_PAIRS = 6            # = LY.FAC_PAIRS_MAX


def faction_args(text):
    """'ask:fac v=12 n=4 cur=10 p=a:b,c:d' -> (v, n, cur, [pairs]) or None."""
    parts = str(text or "").split()
    if not parts or parts[0] not in ("ask:fac", "ask:facp"):
        return None
    f = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            f[k] = v
    try:
        v, n, cur = float(f.get("v")), float(f.get("n", 0)), float(f.get("cur", 0))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (v, n, cur)):
        return None
    pairs = [x for x in str(f.get("p", "")).split(",") if x][:FAC_PAIRS]
    return v, n, cur, pairs


def faction_target(loyal, kind, text, who, snaps, gt):
    """The engine's target (-100..100) for a group's number, or None (nothing to add)."""
    q = faction_args(text)
    if q is None:
        return None
    v, _n, _cur, pairs = q
    if kind == "fac":
        adds, known = [], False
        for pr in pairs:
            a, _, b = pr.partition(":")
            if not a or not b:
                continue
            add = 0.0
            for x, y in ((a, b), (b, a)):
                grudge, grat = loyal.remembered(x, y)
                if grudge >= 1:
                    add += FAC_GRUDGE / 2
                if grat >= 0.9:
                    add += FAC_GRATEFUL / 2
                add += FAC_HEARD / 2 * loyal.heard(x, y, gt)
            known = known or add != 0
            adds.append(add)
        if not known or not adds:
            return None
        return max(-100.0, min(100.0, v + sum(adds) / len(adds)))
    if kind == "facp":
        mind = loyal.mind
        if mind is None:
            return None
        total, k = 0.0, 0
        for m in pairs:
            snap = snaps.get(m)
            t, sure, _why = mind.opinion(m, who, gt, snap[0] if snap else None)
            if sure > 0:
                total, k = total + t * 100, k + 1
        if k == 0:
            return None
        return max(-100.0, min(100.0, FAC_BLEND * v + (1 - FAC_BLEND) * total / k))
    return None
