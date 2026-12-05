"""The intent list: a line-for-line mirror of ZNS_Intents.lua.

Both brains speak only this. Keep DEFS, PACES and SOURCES identical to the Lua file; the parity tests compare them
against the real Lua when lupa is installed.
"""

# name -> required params ("?" prefix = optional) and the priority it runs at (higher interrupts lower)
DEFS = {
    "IDLE":       {"params": ["?seconds"], "prio": 0},
    "WAIT":       {"params": ["seconds"], "prio": 0},
    "GO_TO":      {"params": ["x", "y", "?z", "?pace"], "prio": 2},
    "GO_HOME":    {"params": [], "prio": 2},
    "CLAIM_HOME": {"params": ["x", "y", "?z"], "prio": 3},
    "LOOT":       {"params": ["x", "y", "?z", "?want"], "prio": 2},
    "COOK":       {"params": [], "prio": 2},
    "EAT":        {"params": [], "prio": 2},
    "DRINK":      {"params": [], "prio": 2},
    "SLEEP":      {"params": ["?x", "?y", "?z", "?fx", "?fy"], "prio": 1},
    "HOBBY":      {"params": ["name", "?x", "?y", "?z", "?fx", "?fy"], "prio": 1},
    "CHORE":      {"params": ["name", "?x", "?y", "?z", "?fx", "?fy"], "prio": 1},
    "GUARD":      {"params": ["?x", "?y", "?z", "?fx", "?fy", "?h"], "prio": 1},
    "WASH":       {"params": [], "prio": 1},
    "VISIT":      {"params": ["who"], "prio": 2},
    "KNOCK":      {"params": ["x", "y", "?z"], "prio": 2},
    "TALK":       {"params": ["who", "?topic"], "prio": 3},
    "TRADE":      {"params": ["who"], "prio": 3},
    "GIVE":       {"params": ["who", "item", "?count", "?reason"], "prio": 3},
    "ASK":        {"params": ["who", "item"], "prio": 3},
    "DRIVE_TO":   {"params": ["x", "y"], "prio": 2},
    "RIDE_TO":    {"params": ["x", "y"], "prio": 2},   # ZNS_Ride: by bike or raft (a GO_TO the Lua side turns into one)
    "HIDE":       {"params": ["?x", "?y", "?z"], "prio": 8},
    "FLEE":       {"params": ["fromX", "fromY"], "prio": 9},
    "FIGHT":      {"params": ["target"], "prio": 9},
    "CLEAR_ZOMBIES": {"params": ["x", "y", "?z"], "prio": 3},
    "SMALL":      {"params": ["name", "?x", "?y", "?z", "?with", "?player"], "prio": 0},
    "DATE":       {"params": ["who", "kind"], "prio": 3},
    "WELCOME":    {"params": ["who"], "prio": 3},
    "MOMENT":     {"params": ["who", "key"], "prio": 3},
    "GATHER":     {"params": ["spot", "?gid"], "prio": 1},
    "BUTCHER":    {"params": ["?x", "?y", "?z", "?target"], "prio": 2},
    "HUNT":       {"params": ["?kind", "?x", "?y", "?z"], "prio": 2},
    "LEARN":      {"params": ["?name", "?kind", "?who"], "prio": 1},
    "BREAKDOWN":  {"params": ["kind", "?reason", "?with"], "prio": 3},
    "CONSOLE":    {"params": ["who"], "prio": 3},
    "HOLIDAY":    {"params": ["name", "?who", "?x", "?y", "?z", "?kind"], "prio": 1},
    "MOURN":      {"params": ["job", "?who", "?gid", "?kind", "?x", "?y", "?z"], "prio": 1},
    "COMMUNITY":  {"params": ["job", "?x", "?y", "?z", "?gid", "?kind"], "prio": 1},
    # bodies and the house (ZNS_Corpses, ZNS_LifeDetails): offered by the BodyActs / Corpses advisers
    "SEARCH_BODY":  {"params": ["x", "y", "?z"], "prio": 1},
    "CLEAR_BODIES": {"params": ["?x", "?y", "?z"], "prio": 1},
    "PUT_DOWN":     {"params": ["x", "y", "?z"], "prio": 3},
    "RESCUE":       {"params": ["who"], "prio": 4},
    "GENERATOR":    {"params": ["x", "y", "?z", "?kind"], "prio": 1},
    # work (ZNS_Hiring, ZNS_Roles, ZNS_DriveLife): never sent by the engine except WORK as an adviser's offer
    "JOB":          {"params": ["kind", "?x", "?y", "?z", "?who"], "prio": 3},
    "WORK":         {"params": ["kind", "?x", "?y", "?z", "?who"], "prio": 2},
    "RIDE_WITH":    {"params": ["who", "?vid"], "prio": 3},
    # ZNS_Awareness's mark board (build 2): goes to look at a sound or a glimpse. Only ever an adviser's offer from
    # the engine's side (from "Awareness"): the mark, the leash and the personality roll are Lua's
    "INVESTIGATE":  {"params": ["x", "y", "?z", "?kind", "?who", "?key"], "prio": 2},
}

PACES = {"walk", "sneak", "run"}
SOURCES = {"lua", "python", "player"}
# what a "heard something" re-think may cut short (= I.PASSIVE, ZNS_Brain.heardCut)
PASSIVE = {"IDLE", "WAIT", "SMALL", "HOBBY", "CHORE", "GUARD", "GATHER"}


def passive(it):
    return isinstance(it, dict) and _has(PASSIVE, it.get("name"))


def make(npc_id, name, params=None, source="lua", now=0, ttl=600, seq=0):
    """Make an intent; `now` and `ttl` in game seconds. Same keys as I.make."""
    return {
        "npc": npc_id,
        "name": name,
        "p": params if params is not None else {},
        "src": source if source is not None else "lua",
        "seq": seq if seq is not None else 0,
        "exp": (now or 0) + (ttl if ttl is not None else 600),
    }


def check(it, now=None):
    """Check an intent before running it; returns (ok, reason). Same rules and reason strings as I.check."""
    if not isinstance(it, dict):
        return False, "not a table"
    d = _get(DEFS, it.get("name"))
    if d is None:
        return False, "unknown intent " + _lua_tostring(it.get("name"))
    if not _has(SOURCES, it.get("src")):
        return False, "bad source " + _lua_tostring(it.get("src"))
    exp = it.get("exp")
    if now is not None and exp is not None and now > exp:
        return False, "expired"
    p = it.get("p") or {}
    if not isinstance(p, dict):
        # Lua would throw indexing a non-table here; the bridge rejects it before check() on both sides
        return False, "bad params"
    for key in d["params"]:
        if not key.startswith("?") and p.get(key) is None:
            return False, "missing " + key
    pace = p.get("pace")
    if pace is not None and not _has(PACES, pace):
        return False, "bad pace " + _lua_tostring(pace)
    return True, None


def prio(it):
    d = _get(DEFS, it.get("name")) if isinstance(it, dict) else None
    if d is None:
        return -1
    return d["prio"]


def can_interrupt(current, new, now=None):
    """May `new` replace `current`? Reflexes (high prio) always win; equal prio only if current is finished/expired."""
    if current is None:
        return True
    if now is not None and current.get("exp") is not None and now > current["exp"]:
        return True
    return prio(new) > prio(current)


# a Lua table lookup never throws; a Python one does for unhashable keys (a list or dict from a bad JSON line)
def _get(table, key):
    return table.get(key) if isinstance(key, str) else None


def _has(table, key):
    return isinstance(key, str) and key in table


def _lua_tostring(v):
    if v is None:
        return "nil"
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)
