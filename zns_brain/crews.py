"""Crews and circles: NPC crew choices (lane L11, docs/SIMS4_STUDY_2026-12-12.md row 9.5, Nin's decision 10).

Lua (server/ZNS/ZNS_Crews.lua) asks only while we think and our hb.decide names "crew"; it keeps its own plain rule
(shared/ZNS/ZNS_CrewData.lua) and uses it whenever we don't answer within a few seconds, so crews never wait on us.
The rules below MIRROR that data file (python/tests/test_crews.py checks the parity through the real Lua). We only
choose; Lua checks every answer (known activities and rules, members from the friends it sent, room in each crew) and
runs the meetings. Nothing here touches fights or danger: meetings carry the calm check on the Lua side.

`crew` line: { npc = "~crew:<npc id>", aid, d = { kind = "found" | "join", ... } }
  found: d = { lead = { id, t (personality type), likes = { act: 1 | -1 }, n (crews it is in) },
               friends = [ { id, t, band (how they see the lead), lk, tr, n, ta = { act: 1 | -1 } } ], shore }
         answer: acts = [1-2], rules = [0-2], day = 0..6, members = [friend ids] (no acts = "not now")
  join:  d = { npc = { id, t, band, lk, tr, n, ta (taste of the crew's first activity) }, acts, rules, size, mode }
         answer: yes = true | false
answer: call "crew" { aid, v = 1, why, <the answer's fields> }, flat (Lua's B.flatArgs: one table level below args)

What the Brain does better than Lua's rule: Lua picks the activity by the founder's leanings with a dice roll; we pick
what fits the whole group (the founder counts most, each friend who'd say yes counts half), the rules the same way,
and a day from the founder's id so the same NPC always keeps the same day.
"""

import logging
import math

log = logging.getLogger("zns_brain")

# ---- mirror of shared/ZNS/ZNS_CrewData.lua (the parity test compares every table and score below)
ACT_ORDER = ["fish", "cards", "watch", "drills", "supplies"]
RULE_ORDER = ["noOneBehind", "noGuns", "shareCatch", "showUp"]
MIN_MEMBERS = 3
MAX_MEMBERS = 6
MAX_ACTS = 2
MAX_RULES = 2
PER_NPC = 2
ACT_LEAN = {
    "social": {"cards": 4, "fish": 2, "supplies": 1, "watch": 1, "drills": 1},
    "quiet": {"fish": 4, "cards": 1, "watch": 2},
    "reserved": {"fish": 3, "cards": 2, "watch": 2},
    "loner": {"fish": 3, "watch": 1},
    "grump": {"cards": 2, "fish": 2, "watch": 1},
    "coward": {"watch": 4, "supplies": 2, "cards": 1},
    "medic": {"supplies": 3, "cards": 2, "watch": 1},
    "protector": {"watch": 4, "drills": 3, "supplies": 1},
    "fighter": {"drills": 4, "watch": 2},
    "reckless": {"drills": 3, "cards": 2, "supplies": 2},
    "survivor": {"supplies": 2, "fish": 2, "watch": 2, "drills": 1, "cards": 1},
    "hoarder": {"supplies": 4, "fish": 1},
    "scavenger": {"supplies": 4, "fish": 1, "drills": 1},
}
RULE_LEAN = {
    "social": {"showUp": 3, "shareCatch": 2, "noOneBehind": 1},
    "quiet": {"noGuns": 2, "shareCatch": 1},
    "reserved": {"noGuns": 2, "showUp": 1},
    "loner": {"noGuns": 1, "shareCatch": 1},
    "grump": {"showUp": 3, "noGuns": 1},
    "coward": {"noOneBehind": 3, "noGuns": 2},
    "medic": {"noOneBehind": 4, "noGuns": 1, "shareCatch": 1},
    "protector": {"noOneBehind": 4, "showUp": 1},
    "fighter": {"noOneBehind": 3, "showUp": 1},
    "reckless": {"showUp": 1, "noOneBehind": 1},
    "survivor": {"noOneBehind": 2, "shareCatch": 2, "showUp": 1},
    "hoarder": {"showUp": 2, "noGuns": 1},
    "scavenger": {"shareCatch": 2, "noOneBehind": 1},
}
TASTE_LIKE = 3
TASTE_HATE = -99
SHORE_BONUS = 2
ACCEPT_MIN = 10
BAND_PTS = {"partner": 20, "close": 16, "friend": 12, "known": 2, "stranger": -20, "rival": -40}
TYPE_PTS = {"social": 4, "loner": -8, "grump": -4, "reserved": -2, "quiet": -2}

# ---- the Brain's own weights (not mirrored: Lua doesn't do this)
MEMBER_W = 0.5          # each friend who'd say yes counts half the founder in what the crew does
SECOND_PCT = 0.6        # a second activity / rule only when it weighs at least this much of the first
MAX_FRIENDS = 8


def _num(v, d=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d


def _str(v, n=40):
    return isinstance(v, str) and 0 < len(v) <= n


def _tastes(v):
    """{act: 1 | -1} from a Lua table (an empty one may arrive as a list)."""
    if not isinstance(v, dict):
        return {}
    return {k: int(x) for k, x in v.items() if k in ACT_ORDER and x in (1, -1)}


def act_score(ptype, act, taste, shore):
    """= CD.actScore: an activity's weight for a founder; 0 = never."""
    lean = ACT_LEAN.get(ptype or "", ACT_LEAN["survivor"])
    w = lean.get(act, 0)
    if act == "fish":
        if not shore:
            return 0
        w += SHORE_BONUS
    if taste == 1:
        w += TASTE_LIKE
    if taste == -1:
        w += TASTE_HATE
    return max(0, w)


def rule_score(ptype, rule):
    """= CD.ruleScore."""
    return RULE_LEAN.get(ptype or "", RULE_LEAN["survivor"]).get(rule, 0)


def accept_score(f):
    """= CD.acceptScore: will an NPC join a crew it is asked into? Yes at ACCEPT_MIN or more."""
    if not isinstance(f, dict):
        return -100
    crews = _num(f.get("crews"), 0)
    if crews >= PER_NPC or f.get("band") == "rival":
        return -100
    s = BAND_PTS.get(f.get("band") or "stranger", -20)
    s += math.floor((_num(f.get("liking"), 0) + _num(f.get("trust"), 0)) / 10)
    s += TYPE_PTS.get(f.get("ptype") or "", 0)
    if f.get("taste") == 1:
        s += 5
    if f.get("taste") == -1:
        s -= 15
    s -= crews * 3
    return s


def accepts(f):
    return accept_score(f) >= ACCEPT_MIN


def _day_for(npc_id):
    return sum(ord(c) for c in str(npc_id)) % 7


class CrewPlanner:
    """Pure (no memory): runs even without the memory store."""

    name = "crew"

    def found(self, d):
        """The choice for an NPC founder, or ({}, why) when nothing fits."""
        lead = d.get("lead") if isinstance(d.get("lead"), dict) else {}
        if not _str(lead.get("id")):
            return {}, "no founder"
        lt = lead.get("t") if _str(lead.get("t"), 16) else "survivor"
        likes = _tastes(lead.get("likes"))
        shore = d.get("shore") is True
        friends = [f for f in (d.get("friends") or [])[:MAX_FRIENDS] if isinstance(f, dict) and _str(f.get("id"))]
        # the activity the whole group likes best (the founder's taste can rule one out: never a disliked one)
        group = {}
        for act in ACT_ORDER:
            base = act_score(lt, act, likes.get(act), shore)
            if base <= 0:
                continue
            s = float(base)
            for f in friends:
                s += MEMBER_W * act_score(f.get("t") if _str(f.get("t"), 16) else "survivor", act,
                                          _tastes(f.get("ta")).get(act), shore)
            group[act] = s
        if not group:
            return {}, "nothing they'd do together"
        ranked = sorted(group.items(), key=lambda kv: (-kv[1], ACT_ORDER.index(kv[0])))
        acts = [ranked[0][0]]
        if len(ranked) > 1 and ranked[1][1] >= SECOND_PCT * ranked[0][1]:
            acts.append(ranked[1][0])
        first = acts[0]
        # who says yes to that first activity, closest first
        yes = []
        for f in sorted(friends, key=lambda f: (-(_num(f.get("lk")) + _num(f.get("tr"))), str(f.get("id")))):
            fa = {"band": f.get("band"), "liking": _num(f.get("lk")), "trust": _num(f.get("tr")),
                  "crews": _num(f.get("n")), "ptype": f.get("t"), "taste": _tastes(f.get("ta")).get(first)}
            if accepts(fa) and len(yes) < MAX_MEMBERS - 2:
                yes.append(f)
        if len(yes) < MIN_MEMBERS - 1:
            return {}, "too few friends would come for %s" % first
        rules_w = {}
        for rule in RULE_ORDER:
            s = float(rule_score(lt, rule))
            for f in yes:
                s += MEMBER_W * rule_score(f.get("t") if _str(f.get("t"), 16) else "survivor", rule)
            if s > 0:
                rules_w[rule] = s
        rranked = sorted(rules_w.items(), key=lambda kv: (-kv[1], RULE_ORDER.index(kv[0])))
        rules = [r for r, _ in rranked[:1]]
        if len(rranked) > 1 and rranked[1][1] >= SECOND_PCT * rranked[0][1]:
            rules.append(rranked[1][0])
        members = [f["id"] for f in yes]
        why = "%s for %s (%d friends), rules %s" % ("+".join(acts), lead["id"], len(members), "+".join(rules) or "none")
        return {"acts": acts, "rules": rules, "day": _day_for(lead["id"]), "members": members}, why

    def join(self, d):
        n = d.get("npc") if isinstance(d.get("npc"), dict) else {}
        f = {"band": n.get("band"), "liking": _num(n.get("lk")), "trust": _num(n.get("tr")), "crews": _num(n.get("n")),
             "ptype": n.get("t"), "taste": n.get("ta") if n.get("ta") in (1, -1) else 0}
        s = accept_score(f)
        return {"yes": s >= ACCEPT_MIN}, "score %d" % s

    def on_crew(self, npc, msg):
        """The `call` args for a `crew` line, or None."""
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            return None
        kind = d.get("kind")
        if kind == "found":
            a, why = self.found(d)
        elif kind == "join":
            a, why = self.join(d)
        else:
            return None
        log.debug("%s crew %s %s: %s", npc, kind, aid, why)
        out = {"aid": aid, "v": 1, "why": why[:120]}
        out.update(a)
        return out
