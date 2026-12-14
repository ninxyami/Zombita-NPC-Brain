"""Settlement work: who takes which job on a settlement's board (colony S2, docs/SETTLEMENTS_S2_2026-12-08.md).

Lua (server/ZNS/ZNS_SettleWork.lua) asks every few seconds per settlement, only while we think and our hb.decide names
"colony". Lua keeps a standby rule of its own (priority order plus a fair cursor), so a settlement never freezes while
the engine restarts. We only choose WHO does WHAT; Lua checks every pair and runs the real work (real items, real
timed chores). Nothing here makes work easier or faster.

`colony` line: { npc = "~col:<settlement id>", aid, d = {
    h   = the game hour,
    men = [ { id, job (what it does now, "" = nothing), pr = { job: 1..4 } (1 = first; missing / 0 = never),
              sk = { job: 0..10 } (the matching skill), hp, en (energy 0..100), mood (0..100), x, y } ],
    jobs = [ { k (job key), n (workers it can use), x, y } ] } }
answer: call "colony" { aid, v = 1, a = { npc id: job key }, why } (an idle colonist is left out: Lua reads it as "")

The rule, in order of weight: the player's priority (a rank always beats any other reason: ranks are 2 points apart and
everything else together is worth under 2), then skill, then staying on the job it already does (no flip-flopping),
then distance, then a tired or hurt colonist is kept off the heavier jobs. The Pulse priors are not used here: real
players' habits say nothing about a colonist's rota.
"""

import logging
import math

log = logging.getLogger("zns_brain")

RANK_W = {1: 8.0, 2: 6.0, 3: 4.0, 4: 2.0}
SKILL_W = 0.12            # per skill level (10 = 1.2)
KEEP_W = 0.4              # it already does this job
DIST_W = 1 / 120.0        # each tile to walk (capped at 0.3)
DIST_CAP = 0.3
HEAVY = {"haul", "guard", "fire", "water", "fix"}
TIRED_EN = 25             # energy under this: no heavy job
HURT_HP = 50              # health under this: no heavy job
MAX_MEN = 12
MAX_JOBS = 16


def _num(v, d=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d


def _str(v, n=40):
    return isinstance(v, str) and 0 < len(v) <= n


class ColonyPlanner:
    """Pure (no memory): runs even without the memory store."""

    name = "colony"

    def score(self, man, job):
        """The worth of `man` on `job`, or None when it may not take it."""
        pr = man.get("pr") if isinstance(man.get("pr"), dict) else {}
        rank = int(_num(pr.get(job["k"]), 0))
        if rank not in RANK_W:
            return None
        if job["k"] in HEAVY and (_num(man.get("en"), 100) < TIRED_EN or _num(man.get("hp"), 100) < HURT_HP):
            return None
        sk = man.get("sk") if isinstance(man.get("sk"), dict) else {}
        s = RANK_W[rank] + SKILL_W * max(0.0, min(10.0, _num(sk.get(job["k"]), 0)))
        if man.get("job") == job["k"]:
            s += KEEP_W
        if job.get("x") is not None and man.get("x") is not None:
            d = math.hypot(_num(man["x"]) - _num(job["x"]), _num(man.get("y")) - _num(job.get("y")))
            s -= min(DIST_CAP, d * DIST_W)
        return s

    def plan(self, d):
        """{ npc id: job key | "" } and a short why."""
        men = [m for m in (d.get("men") or [])[:MAX_MEN] if isinstance(m, dict) and _str(m.get("id"))]
        jobs = []
        for j in (d.get("jobs") or [])[:MAX_JOBS]:
            if isinstance(j, dict) and _str(j.get("k"), 16):
                n = int(_num(j.get("n"), 1))
                if n > 0:
                    jobs.append({"k": j["k"], "n": min(n, MAX_MEN), "x": j.get("x"), "y": j.get("y")})
        pairs = []
        for m in men:
            for j in jobs:
                s = self.score(m, j)
                if s is not None:
                    pairs.append((s, m["id"], j["k"]))
        # best pair first; ties by job key then npc id, so the answer never depends on dict order
        pairs.sort(key=lambda p: (-p[0], p[2], p[1]))
        left = {j["k"]: j["n"] for j in jobs}
        out = {m["id"]: "" for m in men}
        took = []
        for s, mid, k in pairs:
            if out[mid] == "" and left.get(k, 0) > 0:
                out[mid] = k
                left[k] -= 1
                took.append("%s %s" % (mid, k))
        self.fill_gaps(men, jobs, out, left, took)
        why = ", ".join(took[:6]) if took else "no work fits anyone now"
        return out, why

    @staticmethod
    def _rank(m, k):
        pr = m.get("pr") if isinstance(m.get("pr"), dict) else {}
        r = int(_num(pr.get(k), 0))
        return r if r in RANK_W else 0

    def fill_gaps(self, men, jobs, out, left, took):
        """One swap pass: an idle colonist takes over a job from someone who can also do a job nobody took, when the
        idle one has that job at the same rank or better (so the player's priorities still hold)."""
        by_id = {m["id"]: m for m in men}
        for u in men:
            if out[u["id"]] != "":
                continue
            done = False
            for mid in sorted(out):
                k = out[mid]
                if done or k == "" or mid == u["id"]:
                    continue
                m = by_id[mid]
                ru, rm = self._rank(u, k), self._rank(m, k)
                if ru == 0 or ru > rm or self.score(u, {"k": k}) is None:
                    continue
                for j in sorted(left):
                    if left[j] > 0 and j != k and self.score(m, {"k": j}) is not None:
                        out[u["id"]], out[mid] = k, j
                        left[j] -= 1
                        took.append("%s %s (swap)" % (u["id"], k))
                        done = True
                        break

    def on_colony(self, npc, msg):
        """The `call` args for a `colony` line, or None."""
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            return None
        a, why = self.plan(d)
        # an idle colonist ("") is left out: the bridge refuses an empty string (protocol.flat_args, Lua's B.isStr),
        # so one "" lost the whole answer (lane BRIDGE-DECIDE 12-14); Lua reads a missing id as "" (W.enginePick)
        a = {mid: k for mid, k in a.items() if k}
        if not a:
            return None
        log.debug("%s colony board %s: %s", npc, aid, why)
        return {"aid": aid, "v": 1, "a": a, "why": why[:200]}
