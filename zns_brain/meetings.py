"""Meeting from real co-location, never a coin (Living World S1, 12-12; LIVING_WORLD_V2 Part 2B.2).

Two simulator NPCs meet when their lives put them in the same place at the same time. Once a game hour the Brain turns
where everyone was (presences, from snapshots on-screen and the off-screen ledgers) into opportunities:

| where           | how they cross                                                        |
|-----------------|-----------------------------------------------------------------------|
| a place key     | the same store / loot building, road stretch, refuge, trader stop, hangout or home, the same hour |
| yard            | both out at their homes by day, homes within NEIGHBOUR_TILES (80, = SD.NEIGHBOUR_TILES)          |
| street          | both outside, within STREET_TILES of each other                                                  |

A spatial grid of CELL (50) tiles keeps the street and yard part to one pass. A crossing becomes a meeting only if
both are awake and calm. People who know each other stop and talk; strangers only when the bolder of the two is
sociable enough (or lonely enough) to start it, or the place puts them together (a refuge, a visit, the queue at a
trader, a fire, a fight). Nobody meets more than MAX_MEETS people an hour: the people they know first, then by a
hash of the pair and the hour (the same seed replays the same story).

A presence is a dict: {"npc", "x", "y", "where": home/yard/street/store/houses/road/refuge/trader/hangout/visit,
"place": a key or None, "awake": bool, "calm": bool}. `people[npc]` (appraisal's person dicts) gives traits and state.
"""

from . import appraisal as AP
from . import social_graph as SG

CELL = 50
NEIGHBOUR_TILES = 80
STREET_TILES = 30
TOGETHER = {"refuge", "visit", "trader", "hangout", "home"}   # being there together means meeting
MAX_MEETS = 2                 # meetings an NPC takes in one hour (a crowded refuge too: new faces come slowly)
MAX_MEETS_HOME = 3            # ... in a home (housemates and their visitors all sit together)
APPROACH = 62                 # sociability (+ lonely, + a place where people talk) the bolder stranger needs
LONELY_BONUS = 20
FRIENDLESS_BONUS = 10
KIND_OPEN = 15                # a kind one goes over to someone sitting alone
TALKY_PLACE = {"store": 6, "trader": 12, "hangout": 15, "refuge": 10, "road": 4, "square": 10}
OUTSIDE = {"yard", "street"}


def opener(p, where):
    """How ready p is to start talking to a stranger here."""
    st = (p or {}).get("state") or {}
    v = AP.trait(p, "sociability") + TALKY_PLACE.get(where, 0)
    if st.get("lonely"):
        v += LONELY_BONUS
    if st.get("friendless"):
        v += FRIENDLESS_BONUS
    if st.get("hungry"):
        v -= 15
    if st.get("grieving"):
        v -= 25
    return v


def opens(pa, pb, where):
    """Does one of two strangers start talking? The bolder opener, or a kind one who sees the other is alone."""
    if max(opener(pa, where), opener(pb, where)) >= APPROACH:
        return True
    for x, y in ((pa, pb), (pb, pa)):
        st = (y or {}).get("state") or {}
        if AP.trait(x, "kindness") >= AP.KIND_REACH and (st.get("lonely") or st.get("friendless")) and \
                opener(x, where) + KIND_OPEN >= APPROACH:
            return True
    return False


class Opportunities:
    """One game hour's crossings, worked through in budgeted slices (a busy hour never starves danger answers)."""

    def __init__(self, graph, people):
        self.graph = graph
        self.people = people
        self.queue = []          # candidate pairs this hour, best first
        self.qi = 0              # the next one to look at
        self.gt = None
        self.taken = {}          # npc -> meetings taken this hour
        self.seen = set()

    def start(self, presences, gt):
        """Build this hour's candidate pairs. Returns how many."""
        self.gt = gt
        self.taken = {}
        self.seen = set()
        live = [p for p in presences if p.get("awake", True) and p.get("calm", True)]
        live.sort(key=lambda p: p["npc"])
        cands = {}

        def offer(pa, pb, where, place):
            a, b = pa["npc"], pb["npc"]
            if a == b:
                return
            k = SG.pair_key(a, b)
            if k not in cands:
                cands[k] = (where, place)

        by_place = {}
        grid = {}
        for p in live:
            if p.get("place") is not None:
                by_place.setdefault(p["place"], []).append(p)
            elif p.get("where") in OUTSIDE:
                cell = (int(p["x"] // CELL), int(p["y"] // CELL))
                grid.setdefault(cell, []).append(p)
        for place in sorted(by_place):
            ps = by_place[place]
            for i in range(len(ps)):
                for j in range(i + 1, len(ps)):
                    offer(ps[i], ps[j], ps[i].get("where"), place)
        reach = max(NEIGHBOUR_TILES, STREET_TILES)
        span = int(reach // CELL) + 1
        for (cx, cy) in sorted(grid):
            for p in grid[(cx, cy)]:
                for dx in range(-span, span + 1):
                    for dy in range(-span, span + 1):
                        for q in grid.get((cx + dx, cy + dy), ()):
                            if q["npc"] <= p["npc"]:
                                continue
                            lim = NEIGHBOUR_TILES if p["where"] == "yard" and q["where"] == "yard" else STREET_TILES
                            if (p["x"] - q["x"]) ** 2 + (p["y"] - q["y"]) ** 2 <= lim * lim:
                                offer(p, q, "yard" if lim == NEIGHBOUR_TILES else "street", None)
        hour = int(gt // 3600)
        ranked = []
        for (a, b), (where, place) in cands.items():
            ra, rb = self.graph.peek(a, b), self.graph.peek(b, a)
            fam = max(ra["familiarity"] if ra else 0, rb["familiarity"] if rb else 0)
            if where in TOGETHER:
                prio = 3
            elif fam >= AP.KNOWN_FAM:
                prio = 2
            else:
                prio = 1
            ranked.append((-prio, -fam, SG.tiebreak(a, b, hour), a, b, where, place))
        ranked.sort()
        self.queue = ranked
        self.qi = 0
        return len(ranked)

    def run(self, budget=None):
        """Turn candidates into meetings until the queue is empty or the budget runs out. Returns
        [(a, b, where, place)]; call again next turn for the rest (`more` says if any is left)."""
        out = []
        while self.qi < len(self.queue):
            if budget is not None and budget.out():
                break
            negp, negfam, _, a, b, where, place = self.queue[self.qi]
            self.qi += 1
            cap = MAX_MEETS_HOME if where in ("home", "visit") else MAX_MEETS
            if self.taken.get(a, 0) >= cap or self.taken.get(b, 0) >= cap:
                continue
            if -negp == 1:
                if not opens(self.people.get(a), self.people.get(b), where):
                    continue
            self.taken[a] = self.taken.get(a, 0) + 1
            self.taken[b] = self.taken.get(b, 0) + 1
            out.append((a, b, where, place))
        return out

    @property
    def more(self):
        return self.qi < len(self.queue)


def hour_meetings(graph, people, presences, gt, budget=None):
    """The whole hour at once (the town sim, tests). Returns [(a, b, where, place)]."""
    op = Opportunities(graph, people)
    op.start(presences, gt)
    return op.run(budget)
