"""The Brain's per-turn time budget (Living World S1, 12-12; LIVING_WORLD_V2 Part 4.3).

Before S1 the Brain decided every NPC Lua asked about in one turn, however many there were. With 300 NPCs, more
options and the social pass, one busy turn could hold up danger answers. Now a turn spends at most BUDGET_MS on
decisions (like crows.py and boss.py's BUDGET_MS 8 for their own passes): NPCs in danger or with an urgent need go
first, the rest stay asked and are decided next turn (a turn is ~0.1 s, Lua waits Br.PY_WAIT_MS 4 s before its own
planner decides). At least MIN_DECIDE NPCs are decided every turn, so nobody waits forever on a slow machine.
"""

import time

BUDGET_MS = 25.0
MIN_DECIDE = 2
SOCIAL_MS = 8.0        # the hourly social pass (meetings + appraisals) per turn; the rest waits for the next turn


class TurnBudget:
    def __init__(self, ms=BUDGET_MS, clock=time.perf_counter):
        self.ms = ms
        self.clock = clock
        self.t0 = clock()

    def spent_ms(self):
        return (self.clock() - self.t0) * 1000.0

    def left_ms(self):
        return self.ms - self.spent_ms()

    def out(self):
        return self.spent_ms() >= self.ms


def order(npcs, urgent):
    """NPCs to decide, the urgent ones first (urgent(npc) -> bool), then by id so it replays."""
    return sorted(npcs, key=lambda n: (0 if urgent(n) else 1, n))


def split(npcs, urgent, decide, budget, min_decide=MIN_DECIDE):
    """Decide NPCs in order until the budget is out (always at least min_decide). Returns (results, left) where
    left = the NPCs not decided this turn (keep them asked)."""
    todo = order(npcs, urgent)
    done = []
    for i, npc in enumerate(todo):
        if i >= min_decide and budget.out():
            return done, todo[i:]
        done.append((npc, decide(npc)))
    return done, []
