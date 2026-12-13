"""Getting to know each other from what really happened (Living World S1, 12-12; LIVING_WORLD_V2 Part 2B.3).

Each meeting is appraised from four things the Brain knows: affinity (a fixed number per pair from birth traits, the
exact So.compat of ZNS_Social.lua), what happened (talked, helped, fought zombies together, saved a life, argued,
stole, ran away), their state (hungry and scared people are short with each other, lonely people warm up faster) and
history (earlier meetings, shared events, the bonds.py fading rules in social_graph.fade_day).

Shared experiences count far more than small talk: one rescue can make a friend, ten chats make an acquaintance.
Every step is a threshold on familiarity, liking, trust, respect and attraction. No coins anywhere: the same facts
give the same numbers (tie-breaks use social_graph.tiebreak, a hash of the pair and the hour).

A person here is a plain dict (from a snapshot record, the cast, or the town sim):
    {"id", "name", "first", "sex" "M"/"F", "age", "ptype", "traits": {bravery, kindness, greed, sociability,
     tidiness, curiosity, patience}, "attract": "any"/"men"/"women" (absent = any, the default sandbox),
     "tastes": {"likes": [...], "dislikes": [...]} (lane L2, optional),
     "state": {"hungry": bool, "scared": bool, "lonely": bool, "grieving": bool,
               "friendless": bool, "busy": bool}}   (the last two: TownLife works them out from the graph)
"""

from . import cast as CAST
from . import romance as ROMANCE
from . import social_graph as SG

# ------------------------------------------------------------------ thresholds (Part 2B.3)
KNOWN_FAM = 10                       # stranger -> acquaintance: about 3 meetings
FRIEND_LIKING, FRIEND_TRUST, FRIEND_MEETS = 40, 30, 5   # the plan's numbers (Part 2B.3)
BIG_FRIEND_LIKING, BIG_FRIEND_TRUST = 25, 25      # one big shared event is enough with these
FRIEND_DROP_LIKING, FRIEND_DROP_TRUST = 18, 12    # below either: back to acquaintance (bonds rest at 20 / 25)
CLOSE_LIKING, CLOSE_TRUST, CLOSE_DAYS, CLOSE_HELPS = 60, 50, 14, 2
CLOSE_DROP_LIKING = 45
RIVAL_LIKING, RIVAL_CLASHES = -25, 2   # = SD.RIVAL_LIKING
RIVAL_MANY_CLASHES, RIVAL_MANY_LIKING = 3, -15   # or three real clashes and a clear dislike
RIVAL_DROP_LIKING = -10
ENEMY_LIKING = -40                    # plus a grave wrong (a theft, a beating, a death blamed)
ENEMY_DROP_LIKING, ENEMY_DROP_TRUST = -15, -5
BREAKUP_LIKING = 15                   # = SD.BREAKUP_LIKING
# talk
TALK_FAM = 4
TALK_LIKE = 3.5                       # liking a talk adds per point of quality
TALK_LIKE_MAX = 4.0
TALK_TRUST = 3.2                      # trust a good talk adds per point of quality (liking >= 5 first)
TALK_TRUST_CAP = 35                   # small talk alone never builds more trust than this
TALK_CLASH_Q = -0.2                   # a talk this bad is words in the street (a clash)
BUSY_Q = 0.2                          # a talk with someone new lands this much flatter for a "busy" NPC
FRIENDLESS_Q = 0.2                    # ... and this much warmer for one with no friend at all
TASTE_K, TASTE_MAX = 0.05, 0.3        # how much shared tastes (lane L2) add to a pair's affinity and spark
KIND_REACH, KIND_Q = 65, 0.1          # kindness at least this: warmer toward a lonely or friendless one, never "busy"
RIVAL_Q = 0.5                         # a rival (or someone it dislikes, liking <= -20): talks go this much worse
# romance (the same rules as with players: Dating's attraction and taste; decision 17)
ADULT_AGE = 18
ASK_ATTRACTION, ASK_LIKING, ASK_TRUST = 55, 45, 30
YES_ATTRACTION, YES_LIKING, YES_TRUST = 30, 45, 30
ASK_AGAIN_DAYS = 5
ASK_FRIEND_DAYS = 4                   # friends at least this long before either asks
ATTRACT_K = 6.0                       # attraction a meeting adds per point of spark
SPARK_FLOOR = 0.32                    # affinity (+ tastes) a pair needs before any spark: most pairs never have one
TASTE_ATTRACT = 2.0                   # a deed that shows a taste the viewer has (only with a spark)
CHEM_SPREAD = 0.25                    # chemistry: a pair's spark moves this much either way, fixed per world
OLD_FRIENDS_DAMP = 0.3                # friends from before who never got together: that much less spark
OLD_FRIEND_TIES = ("best friends", "old friends", "radio friends", "youth group", "neighbours", "work")
# = ZNS_DatingData DD.PTYPE_TASTE / DD.PTYPE_FLIRT
PTYPE_TASTE = {
    "survivor": ("kind", "funny"), "coward": ("brave", "kind"), "loner": ("clever", "reliable"),
    "social": ("funny", "generous"), "hoarder": ("generous", "reliable"), "medic": ("kind", "reliable"),
    "scavenger": ("generous", "clever"), "grump": ("funny", "reliable"), "reserved": ("clever", "kind"),
    "quiet": ("kind", "clever"), "reckless": ("brave", "funny"), "protector": ("brave", "reliable"),
    "fighter": ("brave", "funny"),
}
PTYPE_FLIRT = {"social": 10, "reckless": 8, "survivor": 2, "fighter": 2, "protector": 0, "medic": 2, "scavenger": 0,
               "hoarder": -3, "coward": -2, "loner": -10, "reserved": -8, "quiet": -6, "grump": -12}
KIN_TIES = ("sisters", "brothers", "cousins", "aunt", "uncle", "godfather", "godmother", "parent", "child", "siblings")

# ------------------------------------------------------------------ what happened
# view = how the receiver (b) sees the doer (a) after it; doer = how the doer sees the receiver. A symmetric event
# applies `view` both ways. big = one of these can make a friend; help = counts toward close friends; wrong = a grave
# wrong (enemies); clash = a clash (rivals); taste = what the doer showed (Dating tastes).
EVENTS = {
    "talk": {"sym": True, "fam": TALK_FAM, "view": {}},
    "wave": {"sym": True, "fam": 2, "view": {}},       # passing in the street: a nod, they know the face a bit more
    "visit": {"sym": True, "fam": 6, "view": {"liking": 3, "trust": 1.5}},
    "hangout": {"sym": True, "fam": 5, "view": {"liking": 2}},
    "travelled": {"sym": True, "fam": 5, "view": {"liking": 2}},
    "traded": {"sym": True, "fam": 3, "view": {"liking": 2, "trust": 3}, "taste": "reliable"},
    "sheltered": {"sym": True, "fam": 8, "view": {"liking": 4, "trust": 4}},
    "fought_together": {"sym": True, "fam": 8, "view": {"liking": 8, "trust": 10, "respect": 8}, "taste": "brave",
                        "help": True},
    "survived_horde": {"sym": True, "fam": 10, "view": {"liking": 10, "trust": 12, "respect": 5}, "big": True,
                       "help": True, "taste": "brave"},
    "saved": {"sym": False, "fam": 10, "view": {"liking": 22, "trust": 25, "respect": 10},
              "doer": {"liking": 12, "trust": 12}, "big": True, "doer_big": True, "help": True, "taste": "brave"},
    "patched": {"sym": False, "fam": 6, "view": {"liking": 10, "trust": 8}, "doer": {"liking": 3}, "help": True,
                "taste": "kind"},
    "shared_food": {"sym": False, "fam": 5, "view": {"liking": 9, "trust": 6}, "doer": {"liking": 3}, "help": True,
                    "taste": "generous"},
    "comforted": {"sym": False, "fam": 5, "view": {"liking": 10, "trust": 8}, "doer": {"liking": 4}, "help": True,
                  "taste": "kind"},
    "note": {"sym": False, "fam": 0, "view": {"liking": 2}},
    "argued": {"sym": True, "fam": 3, "view": {"liking": -7, "trust": -3}, "clash": 1},
    "ran_away": {"sym": False, "fam": 3, "view": {"respect": -12, "trust": -8, "liking": -2},
                 "doer": {"respect": 6}},
    "left_behind": {"sym": False, "fam": 0, "view": {"liking": -10, "trust": -12, "respect": -10}, "clash": 1},
    "stole": {"sym": False, "fam": 2, "view": {"liking": -35, "trust": -45, "fear": 5}, "clash": 3, "wrong": True},
    "beat": {"sym": False, "fam": 2, "view": {"liking": -30, "trust": -30, "fear": 20}, "clash": 3, "wrong": True},
    "blamed_death": {"sym": False, "fam": 0, "view": {"liking": -40, "trust": -30}, "clash": 3, "wrong": True},
    "turned_down": {"sym": False, "fam": 0, "view": {}, "doer": {"liking": -3}},
    "kept_word": {"sym": True, "fam": 0, "view": {"trust": 1.5}, "taste": "reliable"},     # came as they'd said
    "stood_up": {"sym": False, "fam": 0, "view": {"liking": -3, "trust": -2}},             # didn't, for no reason
}
WEIGHT = {"talk": 0.1, "wave": 0.0, "visit": 0.3, "hangout": 0.2, "travelled": 0.2, "traded": 0.3, "sheltered": 0.5,
          "fought_together": 1.0, "survived_horde": 1.5, "saved": 2.0, "patched": 0.8, "shared_food": 0.7,
          "comforted": 0.8, "note": 0.1, "argued": -0.6, "ran_away": -0.8, "stole": -2.0, "beat": -2.0,
          "blamed_death": -2.5, "turned_down": -0.3, "left_behind": -1.0, "kept_word": 0.2, "stood_up": -0.3}

# the people they knew before (cast ties, docs/NPC_ROSTER_2026-12-11.md): starting numbers, viewer -> other
TIE_START = {
    "sisters": {"familiarity": 75, "liking": 55, "trust": 50, "respect": 20},
    "cousins": {"familiarity": 60, "liking": 45, "trust": 40, "respect": 10},
    "aunt": {"familiarity": 65, "liking": 50, "trust": 45, "respect": 15},
    "godfather": {"familiarity": 60, "liking": 50, "trust": 45, "respect": 20},
    "best friends": {"familiarity": 75, "liking": 62, "trust": 55, "respect": 20, "_big": 1, "_helps": 2},
    "old friends": {"familiarity": 50, "liking": 44, "trust": 34, "respect": 10},
    "radio friends": {"familiarity": 22, "liking": 30, "trust": 18},
    "neighbours": {"familiarity": 30, "liking": 14, "trust": 10, "_home": True},
    "church": {"familiarity": 26, "liking": 14, "trust": 10},
    "youth group": {"familiarity": 28, "liking": 18, "trust": 14, "respect": 10},
    "library": {"familiarity": 24, "liking": 12, "trust": 8},
    "work": {"familiarity": 28, "liking": 12, "trust": 10, "respect": 8},
    "teacher": {"familiarity": 30, "liking": 22, "trust": 20, "respect": 25},
    "mentor": {"familiarity": 32, "liking": 25, "trust": 22, "respect": 30},
    "pastor": {"familiarity": 32, "liking": 24, "trust": 22, "respect": 25},
    "business": {"familiarity": 26, "liking": 8, "trust": 14, "respect": 10},
    "trade": {"familiarity": 22, "liking": 8, "trust": 12},
    "exes": {"familiarity": 55, "liking": 4, "trust": 4, "attraction": 12},
    "complicated": {"familiarity": 45, "liking": 2, "trust": 4},
    "crush": {"familiarity": 14, "liking": 18, "trust": 6, "attraction": 30},
    "rivals": {"familiarity": 35, "liking": -28, "trust": -6, "respect": 12, "_clashes": 2},
    "dislike": {"familiarity": 25, "liking": -26, "trust": -12, "_clashes": 2},
    "grudge": {"familiarity": 35, "liking": -30, "trust": -25, "_clashes": 2},
    "debt": {"familiarity": 30, "liking": -18, "trust": -22, "_clashes": 1},
    "arrest": {"familiarity": 25, "liking": -20, "trust": -18, "fear": 5, "_clashes": 1},
}
# a few ties read differently from each side (the cast's own words in "sees" say which side this is)
TIE_SIDE = [
    ("crush", "crush on", {"familiarity": 14, "liking": 12, "trust": 6, "attraction": 0}),   # the one who is liked
    ("complicated", "died for him", {"liking": 18, "trust": 10}),                            # the one who owes a life
    ("arrest", "put him away", {"liking": -28, "trust": -22, "fear": 0, "_clashes": 2}),     # the one who was jailed
]


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def trait(p, k):
    return float(((p or {}).get("traits") or {}).get(k, 50))


def affinity(pa, pb):
    """So.compat (ZNS_Social.lua): personalities close on sociability, kindness, tidiness and patience, kind people
    get on, greedy ones don't. -1..1, the same both ways."""
    keys = ("sociability", "kindness", "tidiness", "patience")
    sim = sum(1 - abs(trait(pa, k) - trait(pb, k)) / 50 for k in keys) / len(keys)
    kind = (trait(pa, "kindness") + trait(pb, "kindness")) / 200 - 0.5
    greed = (trait(pa, "greed") + trait(pb, "greed")) / 200 - 0.5
    return clamp(sim * 0.6 + kind * 0.8 - greed * 0.6, -1, 1)


def _taste_rec(p):
    """A person's tastes in the shape cast.taste_pair reads (rec.taste = {l, d}), or None."""
    p = p or {}
    if isinstance(p.get("taste"), dict):
        return {"taste": p["taste"]}
    t = p.get("tastes")
    if isinstance(t, dict):
        return {"taste": {"l": t.get("likes") or [], "d": t.get("dislikes") or []}}
    return None


def taste_match(pa, pb):
    """Lane L2's likes and dislikes (cast.taste_pair = Lua's ZNS_Taste.pairScore(ra, rb, 0): +2 a shared like,
    +1 a shared dislike, -2 a like the other can't stand), TASTE_K a point, at most +-TASTE_MAX. 0 without tastes."""
    ra, rb = _taste_rec(pa), _taste_rec(pb)
    if ra is None or rb is None:
        return 0.0
    return clamp(TASTE_K * CAST.taste_pair(ra, rb), -TASTE_MAX, TASTE_MAX)


def is_kin(row):
    return bool(row and row.get("kin"))


def open_to(p, q):
    a = (p or {}).get("attract") or "any"
    return a == "any" or (a == "men" and q.get("sex") == "M") or (a == "women" and q.get("sex") == "F")


def can_romance(pa, pb, row_ab=None):
    """Both adults, an age gap people accept (the younger at least half the older's age + 7), not family, each open
    to the other. Traders and Crows never reach here (no lives in the social sim)."""
    if not pa or not pb:
        return False
    aa, ab = pa.get("age"), pb.get("age")
    if aa is None or ab is None or aa < ADULT_AGE or ab < ADULT_AGE:
        return False
    lo, hi = min(aa, ab), max(aa, ab)
    if lo < hi / 2.0 + 7:
        return False
    if is_kin(row_ab):
        return False
    if pa.get("trader") or pb.get("trader"):
        return False
    if not (open_to(pa, pb) and open_to(pb, pa)):
        return False
    # lane L12's shared rule (romance.py = ZNS_RomanceData.lua): the same gates plus the cast's minor always out
    return ROMANCE.can_romance_people(pa, pb, is_kin(row_ab))


def chemistry(a, b, world=0):
    """What traits don't say: two people who just click, or just don't. Fixed for the pair in one world (the same
    both ways, the same every meeting: a cause, not a roll), different in the next world, so the same two
    best friends don't fall for each other on every server. -CHEM_SPREAD..+CHEM_SPREAD."""
    lo, hi = SG.pair_key(str(a), str(b))
    return round((SG.tiebreak("chem", lo, hi, world) * 2 - 1) * CHEM_SPREAD, 3)


def spark(aff, pv, po, chem=0.0):
    """The fixed chemistry of a pair: affinity and shared tastes past SPARK_FLOOR, plus the viewer's own Dating taste
    met by the other's type (a coward drawn to the brave), plus the pair's chemistry in this world. 0 = never more
    than friends."""
    t = aff + taste_match(pv, po) + chem - SPARK_FLOOR
    own = set(tastes_of(pv))
    if own & set(TYPE_SHOWS.get(po.get("ptype"), ())):
        t += 0.1
    return max(0.0, round(t, 3))


# what each type shows without trying (for the spark): the deeds it tends to do
TYPE_SHOWS = {"protector": ("brave", "reliable"), "fighter": ("brave",), "medic": ("kind", "reliable"),
              "social": ("funny", "generous"), "reckless": ("brave", "funny"), "quiet": ("reliable",),
              "reserved": ("clever",), "scavenger": ("clever",), "survivor": ("reliable",), "hoarder": (),
              "coward": (), "loner": ("clever",), "grump": ("reliable",)}


def boldness(p):
    return trait(p, "sociability") + trait(p, "bravery") / 2 + PTYPE_FLIRT.get(p.get("ptype"), 0)


def tastes_of(p):
    return PTYPE_TASTE.get(p.get("ptype"), ())


# ------------------------------------------------------------------ seeding the people they knew before
def seed_tie(graph, viewer, other, kind, sees, gt, other_home=None):
    """Write viewer's starting row about other from a cast tie. Returns the row."""
    start = dict(TIE_START.get(kind) or TIE_START["church"])
    for k, key, over in TIE_SIDE:
        if kind == k and key in (sees or ""):
            start.update(over)
    row = graph.get(viewer, other, gt)
    for f in SG.FIELDS:
        if f in start:
            row[f] = float(start[f])
    row["tie"] = kind
    row["kin"] = kind if kind in KIN_TIES else ""
    row["meets"] = 6 if row["familiarity"] >= 40 else 2
    row["clashes"] = start.get("_clashes", 0)
    row["bigs"] = start.get("_big", 0)
    row["helps"] = start.get("_helps", 1 if row["liking"] >= 40 else 0)
    if start.get("_home") or row["kin"] or row["liking"] >= 40:
        if other_home is not None:
            row["knows_home"], row["home_x"], row["home_y"] = 1, other_home[0], other_home[1]
    row["last_reason"] = "knew them before: " + kind
    graph.touch(viewer, other)
    return row


# ------------------------------------------------------------------ status
def status_for(row, now_gt):
    """The status the numbers give a's row about b (partner is set and dropped by the romance steps, not here)."""
    s = row["status"]
    li, tr = row["liking"], row["trust"]
    if s == "partner":
        return "partner"
    if s == "enemy":
        if li > ENEMY_DROP_LIKING and tr > ENEMY_DROP_TRUST:
            return "rival"
        return "enemy"
    if (row.get("wrongs") or 0) >= 1 and li <= ENEMY_LIKING:
        return "enemy"
    if s == "rival":
        if li > RIVAL_DROP_LIKING:
            s = "acquaintance"
        else:
            return "rival"
    cl = row.get("clashes") or 0
    if (li <= RIVAL_LIKING and cl >= RIVAL_CLASHES) or (li <= RIVAL_MANY_LIKING and cl >= RIVAL_MANY_CLASHES):
        return "rival"
    days = (now_gt - (row["first_gt"] if row["first_gt"] is not None else now_gt)) / 86400.0
    close_ok = li >= CLOSE_LIKING and tr >= CLOSE_TRUST and (row.get("helps") or 0) >= CLOSE_HELPS and \
        (days >= CLOSE_DAYS or row.get("kin") or row.get("tie") in ("best friends", "old friends"))
    if s == "close":
        if li >= CLOSE_DROP_LIKING and tr >= FRIEND_TRUST:
            return "close"
        s = "friend"
    if close_ok and s == "friend":
        return "close"
    friend_ok = (li >= FRIEND_LIKING and tr >= FRIEND_TRUST and row["meets"] >= FRIEND_MEETS) or \
        ((row.get("bigs") or 0) >= 1 and li >= BIG_FRIEND_LIKING and tr >= BIG_FRIEND_TRUST)
    if s == "friend":
        if li >= FRIEND_DROP_LIKING and tr >= FRIEND_DROP_TRUST:
            return "close" if close_ok else "friend"
        return "acquaintance" if row["familiarity"] >= KNOWN_FAM else "stranger"
    if friend_ok:
        return "friend"
    if row["familiarity"] >= KNOWN_FAM:
        return "acquaintance"
    return "stranger"


def restatus(graph, a, b, gt, why=""):
    """Apply status_for to a's row about b. Returns (old, new) when it changed, else None."""
    row = graph.get(a, b, gt)
    new = status_for(row, gt)
    if new != row["status"]:
        old = row["status"]
        row["status"], row["status_gt"] = new, gt
        if why:
            row["last_reason"] = why
        graph.touch(a, b)
        return old, new
    return None


# ------------------------------------------------------------------ one meeting
def talk_quality(graph, viewer, other, pv, po, aff):
    """How a talk lands for the viewer: -1..1."""
    q = aff + taste_match(pv, po)
    sv, so = (pv or {}).get("state") or {}, (po or {}).get("state") or {}
    row = graph.peek(viewer, other)
    bad = row is not None and (row["status"] in SG.BAD or row["liking"] <= -20)
    if sv.get("hungry"):
        q -= 0.35
    if so.get("hungry"):
        q -= 0.25
    if sv.get("scared") or so.get("scared"):
        q -= 0.3
    if sv.get("grieving"):
        q -= 0.2
    if bad:
        # bad blood: being lonely doesn't make a rival good company, and old words come back up
        q -= RIVAL_Q
        return clamp(q, -1, 1)
    if sv.get("lonely"):
        q += 0.3
    if sv.get("friendless"):           # nobody to call a friend: it opens up to anyone who is decent to it
        q += FRIENDLESS_Q
    needy = so.get("lonely") or so.get("friendless")
    kind = trait(pv, "kindness") >= KIND_REACH
    if kind and needy:
        q += KIND_Q                    # a kind one notices someone who is alone and makes room for them
    elif sv.get("busy") and (row is None or row["status"] not in SG.GOOD):
        q -= BUSY_Q                    # a full life with its own people: less room for someone new
    if row is not None and row["liking"] >= 30:
        q += 0.15
    return clamp(q, -1, 1)


class Appraiser:
    """Turns meetings and shared events into number changes, statuses and story lines on a SocialGraph.

    people: {npc id: person dict} (see the module doc). story(gt, a, b, kind, text) is the graph's by default;
    the town sim wraps it to word the lines."""

    def __init__(self, graph, people, words=None, world=0):
        self.graph = graph
        self.people = people
        self.world = world          # this world's id (the server's save): seeds the pairs' chemistry
        self.words = words          # optional: a callable (kind, a, b, gt, place, extra) -> text or None
        self.changes = []           # (gt, a, b, old, new) for the run (metrics read it)

    def person(self, npc):
        return self.people.get(npc) or {"id": npc}

    def _first_contact(self, a, b, gt):
        for v, o in ((a, b), (b, a)):
            row = self.graph.get(v, o, gt)
            if row["first_gt"] is None:
                row["first_gt"] = gt
            if not row["affinity"]:
                row["affinity"] = round(affinity(self.person(v), self.person(o)), 3)

    def _apply(self, v, o, deltas, gt):
        for f, d in deltas.items():
            self.graph.add(v, o, f, d)

    def meet(self, a, b, gt, kinds=("talk",), place=None, hours=1.0, extra=None):
        """One meeting of a and b with what happened in it (kinds, doer first for the one-sided ones: a saved b).
        Returns the status changes [(viewer, other, old, new)]."""
        g = self.graph
        self._first_contact(a, b, gt)
        pa, pb = self.person(a), self.person(b)
        ra, rb = g.get(a, b, gt), g.get(b, a, gt)
        aff = ra["affinity"]
        for v, o, row in ((a, b, ra), (b, a, rb)):
            row["meets"] += 1
            row["hours_together"] = round(row["hours_together"] + hours, 2)
            row["last_gt"] = gt
            if place is not None:
                row["last_place"] = place
            g.touch(v, o)
        out = []
        shown = {a: set(), b: set()}
        talked = False
        for kind in kinds:
            ev = EVENTS.get(kind)
            if ev is None:
                continue
            g.add_shared(a, b, gt, kind, WEIGHT.get(kind, 0), place, symmetric=ev["sym"])
            if kind == "talk" or ev["sym"] and kind in ("visit", "hangout", "travelled", "sheltered"):
                talked = True
            for v, o in ((a, b), (b, a)):
                g.add(v, o, "familiarity", ev.get("fam", 0))
            if ev["sym"]:
                for v, o in ((a, b), (b, a)):
                    self._apply(v, o, ev["view"], gt)
            else:
                self._apply(b, a, ev["view"], gt)            # the receiver about the doer
                self._apply(a, b, ev.get("doer", {}), gt)    # the doer about the receiver
            for v, o in ((a, b), (b, a)) if ev["sym"] else ((b, a),):
                row = g.get(v, o)
                if ev.get("big"):
                    row["bigs"] = (row.get("bigs") or 0) + 1
                if ev.get("help"):
                    row["helps"] = (row.get("helps") or 0) + 1
                if ev.get("clash"):
                    row["clashes"] = (row.get("clashes") or 0) + ev["clash"]
                if ev.get("wrong"):
                    row["wrongs"] = (row.get("wrongs") or 0) + 1
                row["last_reason"] = kind
            if ev.get("taste"):
                shown[a].add(ev["taste"])
                if ev["sym"]:
                    shown[b].add(ev["taste"])
        if talked:
            for v, o in ((a, b), (b, a)):
                pv, po = self.person(v), self.person(o)
                q = talk_quality(g, v, o, pv, po, aff)
                row = g.get(v, o)
                dl = clamp(TALK_LIKE * q, -TALK_LIKE_MAX, TALK_LIKE_MAX)
                if dl > 0:                 # the fonder they are, the less one more chat adds
                    dl *= 1 - max(0.0, row["liking"]) / 150.0
                g.add(v, o, "liking", dl)
                if q > 0.1 and row["liking"] >= 5 and row["trust"] < TALK_TRUST_CAP:
                    g.add(v, o, "trust", min(TALK_TRUST * q, TALK_TRUST_CAP - row["trust"]))
                if q <= TALK_CLASH_Q:
                    row["clashes"] = (row.get("clashes") or 0) + 1
                    row["last_reason"] = "a bad talk"
                if q > 0.3:     # a good laugh or a deep talk shows a taste too
                    shown[o].add("funny" if trait(po, "sociability") >= trait(po, "curiosity") else "clever")
        # attraction: adults open to each other, not family, neither taken by someone else
        if can_romance(pa, pb, ra):
            for v, o in ((a, b), (b, a)):
                pv, row = self.person(v), g.get(v, o)
                if row["status"] in SG.BAD:
                    continue
                other_partner = g.partner_of(v)
                if other_partner is not None and other_partner != o:
                    continue
                chem = chemistry(a, b, self.world)
                if row.get("tie") in OLD_FRIEND_TIES:   # years of being only friends: if it were coming, it'd be here
                    chem -= OLD_FRIENDS_DAMP
                sp = spark(aff, pv, self.person(o), chem)
                if sp <= 0:
                    continue
                da = ATTRACT_K * sp + TASTE_ATTRACT * len(shown[o] & set(tastes_of(pv)))
                if ((pv.get("state") or {}).get("lonely")):
                    da += 0.5
                g.add(v, o, "attraction", da)
        for v, o in ((a, b), (b, a)):
            ch = restatus(g, v, o, gt, why=",".join(kinds))
            if ch is not None:
                out.append((v, o) + ch)
                self.changes.append((gt, v, o) + ch)
        return out

    # ------------------------------------------------------------------ romance (the bolder one asks)
    def maybe_ask(self, a, b, gt):
        """At a calm meeting: the bolder of the two who wants to asks; the other answers by its own numbers.
        Returns ("yes"|"no", asker, other) or None."""
        g = self.graph
        pa, pb = self.person(a), self.person(b)
        ra, rb = g.peek(a, b), g.peek(b, a)
        if ra is None or rb is None or not can_romance(pa, pb, ra):
            return None
        if g.mutual(a, b) not in SG.GOOD or ra["status"] == "partner":
            return None
        if g.partner_of(a) is not None or g.partner_of(b) is not None:
            return None

        def wants(row):
            return row["attraction"] >= ASK_ATTRACTION and row["liking"] >= ASK_LIKING and row["trust"] >= ASK_TRUST \
                and (row["asked_gt"] is None or gt - row["asked_gt"] >= ASK_AGAIN_DAYS * 86400) \
                and gt - (row["status_gt"] or 0) >= ASK_FRIEND_DAYS * 86400

        askers = [x for x in ((a, b, ra, pa), (b, a, rb, pb)) if wants(x[2])]
        if not askers:
            return None
        askers.sort(key=lambda x: (-boldness(x[3]), SG.tiebreak(x[0], x[1], int(gt // 3600))))
        asker, other, row, _ = askers[0]
        row["asked_gt"] = gt
        g.touch(asker, other)
        back = g.get(other, asker)
        if back["attraction"] >= YES_ATTRACTION and back["liking"] >= YES_LIKING and back["trust"] >= YES_TRUST:
            for v, o in ((asker, other), (other, asker)):
                r = g.get(v, o)
                r["status"], r["status_gt"], r["last_reason"] = "partner", gt, "together"
                g.touch(v, o)
                self.changes.append((gt, v, o, "friend", "partner"))
            g.add_shared(asker, other, gt, "together", 1.0, None, symmetric=True)
            return ("yes", asker, other)
        self.meet_event(asker, other, gt, "turned_down")
        return ("no", asker, other)

    def meet_event(self, a, b, gt, kind, place=None):
        """A one-off event between two who may not be together right now (a theft found later, a note on a door)."""
        ev = EVENTS[kind]
        g = self.graph
        self._first_contact(a, b, gt)
        g.add_shared(a, b, gt, kind, WEIGHT.get(kind, 0), place, symmetric=ev["sym"])
        if ev["sym"]:
            for v, o in ((a, b), (b, a)):
                self._apply(v, o, ev["view"], gt)
        else:
            self._apply(b, a, ev["view"], gt)
            self._apply(a, b, ev.get("doer", {}), gt)
        for v, o in ((a, b), (b, a)) if ev["sym"] else ((b, a),):
            row = g.get(v, o)
            row["clashes"] = (row.get("clashes") or 0) + ev.get("clash", 0)
            if ev.get("wrong"):
                row["wrongs"] = (row.get("wrongs") or 0) + 1
            if ev.get("help"):
                row["helps"] = (row.get("helps") or 0) + 1
            if ev.get("big"):
                row["bigs"] = (row.get("bigs") or 0) + 1
            row["last_reason"] = kind
            g.touch(v, o)
        if ev.get("doer_big") and not ev["sym"]:      # a life-or-death moment binds the one who helped too
            row = g.get(a, b)
            row["bigs"] = (row.get("bigs") or 0) + 1
        out = []
        for v, o in ((a, b), (b, a)):
            ch = restatus(g, v, o, gt, why=kind)
            if ch is not None:
                out.append((v, o) + ch)
                self.changes.append((gt, v, o) + ch)
        return out

    def break_up_check(self, a, b, gt):
        """Partners whose liking fell below the break-up line (from real events) split. Returns True on a split."""
        g = self.graph
        ra, rb = g.peek(a, b), g.peek(b, a)
        if ra is None or rb is None or ra["status"] != "partner":
            return False
        if ra["liking"] >= BREAKUP_LIKING and rb["liking"] >= BREAKUP_LIKING:
            return False
        for v, o, r in ((a, b, ra), (b, a, rb)):
            r["status"] = "friend"
            r["attraction"] = min(r["attraction"], 10)
            g.touch(v, o)
            new = status_for(r, gt)
            r["status"], r["status_gt"], r["last_reason"] = new, gt, "broke up"
            self.changes.append((gt, v, o, "partner", new))
        g.add_shared(a, b, gt, "broke_up", -1.0, None, symmetric=True)
        return True
