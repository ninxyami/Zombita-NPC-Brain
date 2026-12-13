"""Grief's way: which of the four ways an NPC grieves (lane L4, docs/LANE_L4_2026-12-12.md, study row 10.2).

Lua (server/ZNS/ZNS_Grief.lua) chooses a way the moment grief starts, by personality type, traits and the emotion it
feels (shared/ZNS/ZNS_GriefData.lua GF.weights / GF.pickWay). When our hb.decide names "grief", Lua also asks us with
an event (kind "grief", who = the dead one, text "ask:w=<lua way>;c=<closeness>;o=<0/1>[;ub=<goal>][;kp=1][;dc=..]")
and takes our answer within GF.ANSWER_H game hours: call "grief" { d = the dead one, w = way, why }.

What we add to Lua's rule (the same weights, mirrored here and checked by tests/test_grief.py):
  - how many friends it has already lost (its memory: friendDied, griefPeace, buried): after two, numb comes easier
  - closeness: a partner or kin weighs toward low and angry
  - killed by a player (kp=1): angry
  - out there (o=1, a cast member who turned and can come back): busy (keeps busy waiting) and a little angry
  - the emotion it feels now and the last moods in its snapshot
The four ways: numb (keeps working, too calm), angry (snaps, fights harder), low (sad, stays in), busy (holding it
together). Nothing here changes how strong anyone is: Lua's floors and the calm check stay where they are.
"""

import logging

log = logging.getLogger("zns_brain")

WAY_IDS = ["numb", "angry", "low", "busy"]

# = ZNS_GriefData GF.TYPE_WAYS / DEFAULT_WAYS / NUDGES / EMO_NUDGE (tests compare them with the real Lua)
TYPE_WAYS = {
    "survivor": {"numb": 2, "angry": 1, "low": 2, "busy": 2},
    "coward": {"numb": 2, "angry": 0.5, "low": 3, "busy": 1},
    "loner": {"numb": 3, "angry": 1, "low": 2, "busy": 1},
    "social": {"numb": 0.5, "angry": 1, "low": 3, "busy": 2},
    "hoarder": {"numb": 2, "angry": 1, "low": 1, "busy": 3},
    "medic": {"numb": 2, "angry": 0.5, "low": 1, "busy": 4},
    "scavenger": {"numb": 1, "angry": 1, "low": 1, "busy": 3},
    "grump": {"numb": 2, "angry": 4, "low": 1, "busy": 1},
    "reserved": {"numb": 4, "angry": 0.5, "low": 2, "busy": 2},
    "quiet": {"numb": 3, "angry": 0.5, "low": 3, "busy": 1},
    "reckless": {"numb": 1, "angry": 3, "low": 1, "busy": 2},
    "protector": {"numb": 1, "angry": 2, "low": 1, "busy": 3},
    "fighter": {"numb": 1, "angry": 3, "low": 0.5, "busy": 3},
}
DEFAULT_WAYS = {"numb": 2, "angry": 1, "low": 2, "busy": 2}
NUDGES = [
    {"trait": "patience", "below": 30, "way": "angry", "add": 1},
    {"trait": "sociability", "above": 70, "way": "low", "add": 1},
    {"trait": "bravery", "above": 65, "way": "busy", "add": 0.5},
    {"trait": "kindness", "above": 70, "way": "low", "add": 0.5},
]
EMO_NUDGE = {"angry": ("angry", 2), "sad": ("low", 1), "tense": ("numb", 1)}
# = GF.CAST[cast id].way and GF.CAST_WAY_ADD: the way each cast member's bio leans to (random NPCs: dice only)
CAST_WAY_ADD = 3
CAST_WAYS = {
    "c01": "busy", "c02": "angry", "c03": "angry", "c04": "numb", "c05": "numb", "c06": "busy", "c07": "busy",
    "c08": "numb", "c09": "numb", "c10": "busy", "c11": "busy", "c12": "busy", "c13": "low", "c14": "low",
    "c15": "angry", "c16": "angry", "c17": "angry", "c18": "busy", "c19": "busy", "c20": "numb", "c21": "low",
    "c22": "low", "c23": "numb", "c24": "numb", "c25": "low", "c26": "angry", "c27": "numb", "c28": "busy",
    "c29": "busy", "c30": "busy",
}

# what the Brain adds
LOSS_KINDS = ("friendDied", "griefPeace", "buried")
LOSSES_NUMB = 2            # this many earlier losses: numb comes easier
LOSS_NUMB_ADD = 1.5
LOSS_LOW_ADD = 0.5
CLOSE_ADD = {"partner": {"low": 1.0, "angry": 0.5}, "kin": {"low": 1.0, "angry": 0.5}}
KILLED_ANGRY_ADD = 2.0
OUT_THERE_ADD = {"busy": 1.0, "angry": 0.5}
MAX_TEXT = 200


def _num(v, d=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def cast_way(rec):
    """The way a cast member's bio leans to (rec.roster.c), or None."""
    r = (rec or {}).get("roster") if isinstance(rec, dict) else None
    return CAST_WAYS.get(r.get("c")) if isinstance(r, dict) else None


def weights(ptype, traits, emo, cast=None):
    """The four ways' weights (= GF.weights): type, then trait nudges, then the emotion it feels now, then a cast
    member's own lean."""
    base = TYPE_WAYS.get(ptype or "", DEFAULT_WAYS)
    w = {k: float(base.get(k, 0)) for k in WAY_IDS}
    traits = traits if isinstance(traits, dict) else {}
    for n in NUDGES:
        v = traits.get(n["trait"])
        if isinstance(v, (int, float)) and not isinstance(v, bool) and \
                (("below" in n and v < n["below"]) or ("above" in n and v > n["above"])):
            w[n["way"]] += n["add"]
    e = EMO_NUDGE.get(emo or "")
    if e is not None:
        w[e[0]] += e[1]
    if cast in w:
        w[cast] += CAST_WAY_ADD
    return w


def pick_way(w, roll):
    """One way from the weights, roll in [0, 1) (= GF.pickWay, same order)."""
    total = sum(max(0.0, w.get(k, 0)) for k in WAY_IDS)
    if total <= 0:
        return "numb"
    at = (roll or 0) * total
    for k in WAY_IDS:
        at -= max(0.0, w.get(k, 0))
        if at < 0:
            return k
    return WAY_IDS[-1]


def parse_ask(text):
    """'ask:w=low;c=friend;o=1;ub=garden' -> {"w": "low", "c": "friend", "o": "1", "ub": "garden"} (None if not one)."""
    if not isinstance(text, str) or not text.startswith("ask:"):
        return None
    out = {}
    for part in text[4:MAX_TEXT].split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()[:8]] = v.strip()[:32]
    return out


def losses(rec, mem=None, npc=None):
    """Earlier losses it remembers (its snapshot's memories, else the memory store)."""
    n = 0
    for m in (rec or {}).get("memories") or []:
        if isinstance(m, dict) and m.get("kind") in LOSS_KINDS:
            n += 1
    if n == 0 and mem is not None and npc is not None:
        try:
            n = len(mem.events(npc, kinds=LOSS_KINDS, limit=20))
        except Exception:          # the store is a nice-to-have here
            n = 0
    return n


class GriefBrain:
    """Answers Lua's "grief" asks. rng: random.Random (the Brain's own, so tests can seed it)."""

    def __init__(self, rng, memory=None):
        self.rng = rng
        self.mem = memory
        self.answered = 0

    def choose(self, rec, ask, mem_losses=0):
        """(way, why) for this NPC and this loss."""
        rec = rec if isinstance(rec, dict) else {}
        w = weights(rec.get("ptype"), rec.get("traits"), rec.get("emo"), cast_way(rec))
        whys = []
        if mem_losses >= LOSSES_NUMB:
            w["numb"] += LOSS_NUMB_ADD
            w["low"] += LOSS_LOW_ADD
            whys.append("lost %d before" % mem_losses)
        close = ask.get("c")
        for k, v in CLOSE_ADD.get(close, {}).items():
            w[k] += v
        if close in CLOSE_ADD:
            whys.append(close)
        if ask.get("kp") == "1":
            w["angry"] += KILLED_ANGRY_ADD
            whys.append("killed by someone")
        if ask.get("o") == "1":
            for k, v in OUT_THERE_ADD.items():
                w[k] += v
            whys.append("out there")
        way = pick_way(w, self.rng.random())
        why = (rec.get("ptype") or "someone") + (": " + ", ".join(whys) if whys else "")
        return way, why[:60]

    def on_ask(self, npc, dead, text, snaps):
        """Lua's event -> the call's args, or None."""
        ask = parse_ask(text)
        if ask is None or not isinstance(dead, str) or not dead:
            return None
        snap = snaps.get(npc) if isinstance(snaps, dict) else None
        rec = snap[0] if snap else {}
        way, why = self.choose(rec, ask, losses(rec, self.mem, npc))
        self.answered += 1
        log.info("%s grieves for %s: %s (%s; Lua had %s)", npc, dead, way, why, ask.get("w"))
        return {"d": dead, "w": way, "why": why}
