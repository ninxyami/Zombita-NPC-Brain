"""Gatherings with goals: who an NPC host asks, and what it hopes for (lane L9, docs/SIMS4_STUDY_2026-12-12.md rows
9.6 and 10.4, Nin's decision 12).

Lua (server/ZNS/ZNS_GatherGoals.lua) runs every get-together and decides how it went from what really happened
(shared/ZNS/ZNS_GatherGoalData.lua: goals per kind, the score, the words). It asks us only when a new NPC-hosted plan
is made while we think and our hb.decide names "gather"; it keeps its own choice (the guests it already picked by
closeness, a newcomer to welcome) when we don't answer within a few seconds, and an answer counts only while nobody
has set off yet. The tables and the score below MIRROR that data file (python/tests/test_gatherings.py runs them
through the real Lua). Nothing here touches danger: the circle's calm check stays on the Lua side.

`gather` line: { npc = "~gather:<host id>", aid, d = {
    kind, size (guests at most), food (the host has food: 0 | 1),
    host = { id, t (personality type), ki (kindness) },
    cands = [ { id, t, sc (the host's liking + trust), ta (taste for this kind, -1..1), new (days here), cast,
                x = [ids it can't stand], c = [ids it is cold with], tw / tc = [ids of a warm / cold tie] } ],
    inv = [the guests Lua picked] } }
answer: call "gather" { aid, v = 1, why, guests = [ids], focus = "welcome" | "mend", ft = [ids] } (flat; no focus:
focus and ft are left out)

What we do better than Lua's rule: Lua asks the closest friends, full stop. We build the group: nobody who can't stand
someone already asked (unless the host is bringing two friends back together), people whose tastes fit the kind,
people who bring what the night needs (a cook for a meal when the host's cupboard is bare, a storyteller for a fire,
someone who keeps the peace when two guests are cold), warm ties from before together, and when the host is kind and
two of its friends fell out, a "make peace" night with both of them asked.
"""

import logging
import math

log = logging.getLogger("zns_brain")

# ---- mirror of shared/ZNS/ZNS_GatherGoalData.lua (the parity test compares every table and the score)
MAX_GOALS = 5
CAP = 20
DANCE_CAP = 3
MAX_CANDS = 8
NEWCOMER_D = 7
MEND_KIND = 55
MEND_SC = 40
CLASH_LIKE = -20
OFFSCREEN_TOP = "good"
GREAT = 0.85
GREAT_MIN = 3
GOOD = 0.45
FIGHT_MOD = -0.12
FIGHT_MIN = -0.3
PLAYER_MOD = 0.05
EXTRA_LAUGH = 0.03
EXTRA_MAX = 0.1
TASTE_MOD = 0.1
TIE_MOD = 0.06
TIE_MAX = 0.15
CROWD_AT = 4

GOALS = {
    "ate": {"w": 3, "sp": "ate"},
    "oneStory": {"w": 2, "c": "st", "min": 1},
    "stories": {"w": 2, "c": "st", "min": 2},
    "memories": {"w": 3, "c": "me", "min": 1},
    "laughs": {"w": 2, "c": "lf", "min": 1},
    "music": {"w": 3, "c": "mu", "min": 2},
    "dance": {"w": 2, "c": "dn", "min": 1},
    "comfort": {"w": 3, "c": "co", "min": 1},
    "noZombie": {"w": 4, "sp": "noZombie"},
    "noFight": {"w": 2, "sp": "noFight"},
    "stayed": {"w": 2, "sp": "stayed"},
    "full": {"w": 2, "sp": "full", "min": 3},
    "honour": {"w": 4, "sp": "honour"},
    "regulars": {"w": 2, "sp": "regulars", "min": 2},
    "allCame": {"w": 3, "sp": "allCame"},
    "welcome": {"w": 3, "sp": "welcome"},
    "mend": {"w": 4, "sp": "mend"},
}
KINDS = {
    "meal": ["ate", "oneStory", "stayed", "noZombie"],
    "fire": ["stories", "laughs", "full", "noZombie"],
    "music": ["music", "dance", "stayed", "noZombie"],
    "cards": ["regulars", "laughs", "noFight", "stayed"],
    "birthday": ["honour", "laughs", "full", "noZombie"],
    "holiday": ["ate", "oneStory", "full", "noZombie"],
    "wake": ["memories", "comfort", "noFight", "stayed"],
    "sendoff": ["memories", "comfort", "full", "noZombie"],
    "burial": ["memories", "comfort", "stayed", "noZombie"],
}
DEFAULT = ["oneStory", "laughs", "stayed", "noZombie"]
CREW = ["allCame", "stayed", "noZombie"]
CREW_ACT = {"fish": "oneStory", "cards": "laughs", "watch": "noFight", "drills": "noFight", "supplies": "oneStory"}
GOODBYE = {"wake", "sendoff", "burial"}
FOR_SOMEONE = {"birthday", "wake", "sendoff", "burial"}
FOCUS = {"welcome": "welcome", "mend": "mend"}
RESULTS = ["cut", "rough", "good", "great"]
RANK = {"cut": 0, "rough": 1, "good": 2, "great": 3}
WORDS = {
    "night": {"cut": "cut short", "rough": "a rough night", "good": "a good night", "great": "a night to remember"},
    "day": {"cut": "cut short", "rough": "a rough day", "good": "a good day", "great": "a day to remember"},
    "goodbye": {"cut": "cut short", "rough": "a hard goodbye", "good": "a proper goodbye",
                "great": "a goodbye to remember"},
}
TASTE = {
    "meal": [["f_hot", "l", 1], ["n_food", "l", 1]],
    "holiday": [["f_hot", "l", 1], ["n_oldDays", "l", 1]],
    "fire": [["p_night", "l", 1], ["p_dark", "d", -1], ["p_woods", "l", 1], ["n_oldDays", "l", 1]],
    "music": [["m_country", "l", 1], ["m_rock", "l", 1], ["m_oldies", "l", 1], ["m_jazz", "l", 1],
              ["n_music", "l", 1], ["h_guitar", "l", 1], ["m_quiet", "l", -1], ["x_noise", "d", -1]],
    "cards": [["i_fun", "l", 1], ["n_oldDays", "l", 1]],
    "birthday": [["x_noise", "d", -1]],
}
TIE_WARM = {"sisters", "old_friends", "neighbours", "teacher", "cousins", "youth_group", "work", "radio_friends",
            "pastor", "mentor", "library", "godfather", "church", "best_friends", "aunt", "crush"}
TIE_COLD = {"exes", "rivals", "grudge", "dislike", "debt", "arrest", "complicated"}
CAST = {
    "c01": {"gb": "co", "k": "meal"}, "c02": {}, "c03": {"k": "fire"}, "c04": {},
    "c05": {"b": "st", "k": "holiday"}, "c06": {"b": "lf", "k": "music"}, "c07": {"b": "fo", "k": "meal"},
    "c08": {"b": "peace"}, "c09": {}, "c10": {"b": "st"}, "c11": {"b": "peace"},
    "c12": {"b": "fo", "k": "holiday"}, "c13": {}, "c14": {}, "c15": {"b": "lf", "k": "music", "nofood": True},
    "c16": {"b": "fo", "k": "meal"}, "c17": {"b": "st"}, "c18": {}, "c19": {"b": "st"}, "c20": {"b": "st"},
    "c21": {"b": "st", "k": "meal"}, "c22": {"b": "fo", "k": "holiday"}, "c23": {}, "c24": {},
    "c25": {"b": "mu", "k": "music"}, "c26": {"b": "lf", "k": "fire"}, "c27": {}, "c28": {}, "c29": {},
    "c30": {"b": "mu", "gb": "co", "k": "sendoff"},
}

# ---- the Brain's own weights (not mirrored: Lua doesn't do this)
CLOSE_W = 1 / 100.0     # the host's liking + trust (0..200) as a small pull: closeness breaks ties
TASTE_W = 0.5           # a guest who loves this kind / can't stand it
NEED_W = 1.0            # brings what an unmet goal needs (a cook when the host has no food)
HELP_W = 0.4            # brings something a goal uses anyway (a storyteller at a fire)
PEACE_W = 0.3           # keeps the peace, with two cold guests in the room
TIE_W = 0.4             # each warm tie with someone already asked (a cold one takes it off)
SOUR_W = -1.0           # the life of the party with no food (cast nofood)
COLD_W = -0.3           # each guest already asked it is cold with (not the mend pair)
MIN_FIT = -0.6          # worse than this: not asked, even with seats left


def _num(v, d=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d


def _str(v, n=40):
    return isinstance(v, str) and 0 < len(v) <= n


def _ids(v):
    """A list of ids from a Lua table (an empty one may arrive as {})."""
    if isinstance(v, dict):
        v = list(v.values())
    if not isinstance(v, list):
        return []
    return [x for x in v if _str(x)]


# ---- pure rules (= GD.*)

def crew_act(kind):
    if not isinstance(kind, str) or not kind.startswith("crew_"):
        return None
    return kind[5:]


def goals_for(kind):
    """= GD.goalsFor."""
    act = crew_act(kind)
    if act is not None:
        out = list(CREW)
        extra = CREW_ACT.get(act)
        if extra is not None and extra not in out:
            out.append(extra)
        return out
    return list(KINDS.get(kind or "", DEFAULT))


def add_focus(goals, focus):
    """= GD.addFocus."""
    g = FOCUS.get(focus or "")
    if g is None or g in goals:
        return goals
    if len(goals) < MAX_GOALS:
        goals.append(g)
    return goals


def word_set(kind, hour):
    """= GD.wordSet."""
    if kind in GOODBYE:
        return "goodbye"
    h = math.floor(_num(hour, 20)) % 24
    return "night" if h >= 17 or h < 6 else "day"


def word(ws, res):
    s = WORDS.get(ws or "night", WORDS["night"])
    return s.get(res or "good", s["good"])


def _count(n, c):
    v = (n or {}).get(c)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def met(goal, f):
    """= GD.met."""
    g = GOALS.get(goal)
    if g is None or f is None:
        return False
    n = f.get("n") or {}
    if "c" in g:
        return _count(n, g["c"]) >= g.get("min", 1)
    sp = g.get("sp")
    if sp == "ate":
        return f.get("ate") is True
    if sp == "noZombie":
        return _count(n, "z") == 0
    if sp == "noFight":
        return _count(n, "fi") == 0
    if sp == "stayed":
        return _count(n, "lv") == 0
    if sp == "full":
        return _num(f.get("came")) >= g.get("min", 3)
    if sp == "honour":
        return f.get("honour") is True
    if sp == "regulars":
        return _num(f.get("regs")) >= g.get("min", 2)
    if sp == "allCame":
        return f.get("allCame") is True
    if sp == "welcome":
        return f.get("welcome") is True
    if sp == "mend":
        return f.get("mend") is True
    return False


def score(goals, f):
    """= GD.score: (result, score, met, missed)."""
    f = f or {}
    n = f.get("n") or {}
    if f.get("cut"):
        return "cut", 0, [], list(goals)
    total = got = 0
    met_list, miss = [], []
    for g in goals:
        d = GOALS.get(g)
        if d is None:
            continue
        total += d["w"]
        if met(g, f):
            got += d["w"]
            met_list.append(g)
        else:
            miss.append(g)
    share = got / total if total > 0 else 0
    fights = _count(n, "fi")
    mod = max(FIGHT_MIN, fights * FIGHT_MOD)
    if _num(f.get("players")) > 0:
        mod += PLAYER_MOD
    laughs = _count(n, "lf")
    if laughs > 2:
        mod += min(EXTRA_MAX, (laughs - 2) * EXTRA_LAUGH)
    taste = max(-1.0, min(1.0, _num(f.get("taste"))))
    mod += taste * TASTE_MOD
    tie = _num(f.get("ties")) * TIE_MOD
    mod += max(-TIE_MAX, min(TIE_MAX, tie))
    sc = max(0.0, share + mod)
    res = "rough"
    if sc >= GREAT and _num(f.get("came")) >= GREAT_MIN and fights == 0:
        res = "great"
    elif sc >= GOOD:
        res = "good"
    if f.get("offscreen") and RANK[res] > RANK[OFFSCREEN_TOP]:
        res = OFFSCREEN_TOP
    return res, math.floor(sc * 100 + 0.5) / 100, met_list, miss


def taste_lean(kind, likes, dislikes, guests):
    """= GD.tasteLean."""
    likes, dislikes = likes or {}, dislikes or {}
    s = 0
    for tid, side, lean in TASTE.get(kind or "", []):
        if (side == "l" and likes.get(tid)) or (side == "d" and dislikes.get(tid)):
            s += lean
    if dislikes.get("x_crowds") and _num(guests) >= CROWD_AT:
        s -= 1
    return max(-1, min(1, s))


def tie_sign(kind):
    if kind in TIE_WARM:
        return 1
    if kind in TIE_COLD:
        return -1
    return 0


def focus_rule(cands):
    """= GD.focusRule: the newest newcomer among the guests."""
    best = best_d = None
    for c in cands or []:
        d = c.get("new")
        if isinstance(d, (int, float)) and not isinstance(d, bool) and d < NEWCOMER_D and (best_d is None or d < best_d):
            best, best_d = c.get("id"), d
    if best is not None:
        return "welcome", [best]
    return None, None


# ---- the Brain's choice

def _needs(kind, goals, food):
    """What the night lacks unless someone brings it: counter -> weight."""
    need = {}
    gs = set(goals)
    if "ate" in gs and not food:
        need["fo"] = NEED_W
    for g, c in (("stories", "st"), ("oneStory", "st"), ("laughs", "lf"), ("music", "mu"), ("comfort", "co"),
                 ("memories", "co")):
        if g in gs:
            need.setdefault(c, HELP_W)
    return need


def _brings(cand, kind):
    row = CAST.get(cand.get("cast") or "", {})
    b = row.get("b")
    if kind in GOODBYE and row.get("gb") is not None:
        b = row["gb"]
    return b, row


class GatherPlanner:
    """Pure (no memory): runs even without the memory store."""

    name = "gather"

    def choose(self, d):
        """({guests, focus, ft}, why) or ({}, why) when nothing fits (Lua keeps its own)."""
        kind = d.get("kind") if _str(d.get("kind"), 24) else "meal"
        size = int(max(1, min(6, _num(d.get("size"), 6))))
        food = _num(d.get("food")) >= 1
        host = d.get("host") if isinstance(d.get("host"), dict) else {}
        cands = [c for c in (d.get("cands") or [])[:MAX_CANDS] if isinstance(c, dict) and _str(c.get("id"))]
        if not cands:
            return {}, "no candidates"
        by_id = {c["id"]: c for c in cands}
        for c in cands:
            c["_x"] = set(_ids(c.get("x")))
            c["_c"] = set(_ids(c.get("c")))
            c["_tw"] = set(_ids(c.get("tw")))
            c["_tc"] = set(_ids(c.get("tc")))
        goals = goals_for(kind)
        need = _needs(kind, goals, food)
        picked, focus, ft = [], "", []
        # a kind host may bring two friends who fell out back together (never at a goodbye or a party for someone)
        if _num(host.get("ki"), 50) >= MEND_KIND and kind not in FOR_SOMEONE and size >= 2:
            pairs = []
            for i, a in enumerate(cands):
                for b in cands[i + 1:]:
                    cold = b["id"] in a["_c"] or a["id"] in b["_c"]
                    hate = b["id"] in a["_x"] or a["id"] in b["_x"]
                    if cold and not hate and _num(a.get("sc")) >= MEND_SC and _num(b.get("sc")) >= MEND_SC:
                        pairs.append((-(_num(a.get("sc")) + _num(b.get("sc"))), a["id"], b["id"]))
            if pairs:
                pairs.sort()
                _, ia, ib = pairs[0]
                picked = [ia, ib]
                focus, ft = "mend", [ia, ib]
        mend = set(ft)

        def fit(c):
            f = _num(c.get("sc")) * CLOSE_W + max(-1.0, min(1.0, _num(c.get("ta")))) * TASTE_W
            b, row = _brings(c, kind)
            if b == "peace":
                cold_room = any(o in by_id[p]["_c"] for p in picked for o in picked if o != p)
                f += PEACE_W if (cold_room or focus == "mend") else 0
            elif b is not None and b in need:
                f += need[b]
            if row.get("nofood") and not food and b != "fo":
                f += SOUR_W
            for p in picked:
                if p in c["_tw"] or c["id"] in by_id[p]["_tw"]:
                    f += TIE_W
                if p in c["_tc"] or c["id"] in by_id[p]["_tc"]:
                    f -= TIE_W
                if (p in c["_c"] or c["id"] in by_id[p]["_c"]) and not (c["id"] in mend and p in mend):
                    f += COLD_W
            return f

        while len(picked) < size:
            best, best_f = None, None
            for c in cands:
                cid = c["id"]
                if cid in picked:
                    continue
                if any(cid in by_id[p]["_x"] or p in c["_x"] for p in picked):
                    continue        # can't stand someone already asked: they'd only fight
                f = fit(c)
                if best_f is None or f > best_f or (f == best_f and cid < best):
                    best, best_f = cid, f
            if best is None or best_f < MIN_FIT:
                break
            picked.append(best)
            b, _ = _brings(by_id[best], kind)
            if b in need and need[b] == NEED_W:
                need[b] = HELP_W            # one cook is enough
        if not picked:
            return {}, "nobody fits"
        if not focus:
            f2, ids2 = focus_rule([{"id": p, "new": by_id[p].get("new")} for p in picked])
            if f2 is not None and kind not in FOR_SOMEONE:
                focus, ft = f2, ids2
        why = "%s for %s: %d asked%s" % (kind, host.get("id") or "?", len(picked),
                                         (", focus %s" % focus) if focus else "")
        return {"guests": picked, "focus": focus, "ft": ft}, why

    def on_gather(self, npc, msg):
        """The `call` args for a `gather` line, or None."""
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            return None
        a, why = self.choose(d)
        log.debug("%s gather %s: %s", npc, aid, why)
        out = {"aid": aid, "v": 1, "why": why[:120]}
        out.update(a)
        # no focus = no field: the bridge refuses an empty string (protocol.flat_args, Lua's B.isStr), so focus ""
        # lost the whole answer (lane BRIDGE-DECIDE 12-14); Lua reads a missing focus as none (GG.fromEngine)
        if not out.get("focus"):
            out.pop("focus", None)
            out.pop("ft", None)
        return out
