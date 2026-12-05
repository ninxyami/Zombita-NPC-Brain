"""The NPC record: a mirror of ZNS_Schema.lua. An NPC IS this record; a body is only a puppet built from it.

Records are plain dicts with the SAME keys as the Lua tables (camelCase: moodScore, memoryNext), so one JSON shape is
read and written by both brains. Lua-isms kept on purpose:
- memory is a ring stored as a list; memoryNext is the 1-based Lua slot of the next write.
- `home` and `intent` are None (JSON null / absent) when Lua has nil.
"""

RECORD_VERSION = 2   # ZNS_Schema.lua: 2 = rec.rev + nested items (10-22)

# needs 0..100, 100 = fully satisfied; drain = points lost per game hour
NEEDS = ["hunger", "thirst", "energy", "safety", "social", "comfort", "fun", "hygiene"]
NEED_DRAIN = {"hunger": 4, "thirst": 6, "energy": 4, "safety": 0, "social": 2, "comfort": 2, "fun": 3, "hygiene": 2}

# personality 0..100, fixed at birth
TRAITS = ["bravery", "kindness", "greed", "sociability", "tidiness", "curiosity", "patience"]

KINDS = {"survivor", "hostile"}

MOODS = ["terrified", "miserable", "sad", "uneasy", "fine", "content", "happy"]

REL_FIELDS = ["trust", "liking", "familiarity", "fear", "debt"]


def clamp(v, lo, hi):
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def _or(v, default):
    """Lua `v or default`: only nil (None) and false fall through. 0 and "" are truthy in Lua."""
    return default if v is None or v is False else v


def new_record(id_, kind, x, y, z=None, name=None, rand=None):
    """S.newRecord. `rand(n)` returns 0..n-1 (the game's ZombRand); pass a seeded one for repeatable records."""
    if rand is None:
        import random
        rand = lambda n: random.randrange(n)  # noqa: E731
    rec = {
        "v": RECORD_VERSION,
        "id": id_,
        "kind": kind,
        "name": name if name is not None else "Survivor " + str(id_),
        "alive": True,
        "x": x, "y": y, "z": _or(z, 0),
        "home": None,
        "needs": {},
        "traits": {},
        "moodScore": 60,
        "memory": [],
        "memoryNext": 1,
        "rel": {},
        "intent": None,
        "born": 0,
        # Lua builds this table literal before the need/trait loops, so the rolls come in the same order
        "supplies": {"food": rand(3), "water": rand(3)},
    }
    for k in NEEDS:
        rec["needs"][k] = 70 + rand(31)
    for k in TRAITS:
        rec["traits"][k] = 10 + rand(81)
    return rec


def mood_name(rec):
    # Lua: math.floor(x + 0.5) + 1 into a 1-based list
    import math
    idx = math.floor(clamp(_or(rec.get("moodScore"), 50), 0, 100) / 100 * (len(MOODS) - 1) + 0.5)
    return MOODS[idx]


MOODLET_SUM_MAX = 40


def _moodlets(rec):
    """rec.moodlets as a list (Lua sends an empty table as {} or [])."""
    lst = rec.get("moodlets")
    return lst if isinstance(lst, list) else []


def moodlet_sum(rec):
    """S.moodletSum: the moodlets' points together (ZNS_Mood), kept in -MOODLET_SUM_MAX..MOODLET_SUM_MAX."""
    total = 0
    for m in _moodlets(rec):
        if isinstance(m, dict) and _is_num(m.get("p")):
            total = total + m["p"] * _or(m.get("n"), 1)
    return clamp(total, -MOODLET_SUM_MAX, MOODLET_SUM_MAX)


def mood_ceiling(rec):
    """S.moodCeiling: the lowest mood ceiling a moodlet holds (grief, worry, a bite), None when none."""
    cap = None
    for m in _moodlets(rec):
        if isinstance(m, dict) and _is_num(m.get("c")) and (cap is None or m["c"] < cap):
            cap = m["c"]
    return cap


def tick_needs(rec, hours, drain=1):
    """Needs drain over game hours; mood eases toward the needs average plus the moodlets, under any ceiling. Layer 3
    is Lua's job: Python only uses this to project a snapshot forward, never to overwrite the game's numbers.
    drain = the needsDrain sandbox option (x, the cozy-to-brutal dial), as Lua's ZNS.Schema.tickNeeds reads it."""
    total = 0
    for k in NEEDS:
        v = clamp(_or(rec["needs"].get(k), 50) - NEED_DRAIN.get(k, 0) * drain * hours, 0, 100)
        rec["needs"][k] = v
        total = total + v
    target = clamp(total / len(NEEDS) + moodlet_sum(rec), 0, 100)
    rec["moodScore"] = clamp(rec["moodScore"] + (target - rec["moodScore"]) * min(1, hours * 0.25), 0, 100)
    cap = mood_ceiling(rec)
    if cap is not None and rec["moodScore"] > cap:
        rec["moodScore"] = cap


def rel_for(rec, who):
    r = rec["rel"].get(who)
    if r is None:
        r = {"trust": 0, "liking": 0, "familiarity": 0, "fear": 0, "debt": 0}
        rec["rel"][who] = r
    return r


def bump_rel(rec, who, field, delta):
    """Change one relationship number, kept in -100..100."""
    r = rel_for(rec, who)
    r[field] = clamp(_or(r.get(field), 0) + delta, -100, 100)
    return r[field]


def remember(rec, size, t, kind, who, text):
    """Memory ring: the newest `size` events, oldest overwritten first. memoryNext is the Lua 1-based slot."""
    slot = _or(rec.get("memoryNext"), 1)
    mem = rec["memory"]
    entry = {"t": t, "kind": kind, "who": who, "text": text}
    while len(mem) < slot - 1:
        # never happens with records Lua wrote (the ring fills 1..size in order); keeps the list dense if it does
        mem.append(None)
    if slot - 1 < len(mem):
        mem[slot - 1] = entry
    else:
        mem.append(entry)
    slot = slot + 1
    if slot > size:
        slot = 1
    rec["memoryNext"] = slot


def recall(rec, size):
    """Events newest first."""
    out = []
    mem = rec["memory"]
    slot = _or(rec.get("memoryNext"), 1) - 1
    for _ in range(size):
        if slot < 1:
            slot = size
        m = mem[slot - 1] if slot - 1 < len(mem) else None
        if m is None:
            break
        out.append(m)
        slot = slot - 1
    return out


def validate(rec):
    """Same checks and reason strings as S.validate. Returns (ok, reason)."""
    if not isinstance(rec, dict):
        return False, "not a table"
    if not isinstance(rec.get("id"), str):
        return False, "id"
    kind = rec.get("kind")
    if not (isinstance(kind, str) and kind in KINDS):
        return False, "kind " + ("nil" if kind is None else str(kind))
    if not _is_num(rec.get("x")) or not _is_num(rec.get("y")):
        return False, "position"
    if not isinstance(rec.get("needs"), dict) or not isinstance(rec.get("traits"), dict):
        return False, "needs/traits"
    return True, None


def _is_num(v):
    # Lua type(v) == "number"; bool is an int subclass in Python, so rule it out
    return isinstance(v, (int, float)) and not isinstance(v, bool)
