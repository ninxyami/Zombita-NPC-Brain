"""The bridge wire format: one JSON object per line. Contract: docs/PYTHON_BRIDGE_2026-10-22.md.

The Lua side (media/lua/server/ZNS/ZNS_Bridge.lua) applies the same checks; keep the two in step. Every check returns
(ok, reason) like the Lua side.
"""

import json
import math

from . import intents, schema

PROTO = 1                       # bridge protocol version, "v" on every line
PROTOS = [1]                    # protocols this engine speaks (the version handshake, hb.protos)
ENGINE_VERSION = "1.0.0"        # the NPC Brain engine (hb.engine); Lua's ZNS_Bridge B.MIN_ENGINE is the oldest it takes
MIN_MOD = "0.0.1"               # the oldest mod version this engine works with (hb.minMod)
OUT_FILE = "zns_out.txt"        # Lua -> Python: events, results, snapshots, free-talk lines, heartbeat
IN_FILE = "zns_in.txt"          # Python -> Lua: intents, memory facts, relationship changes, speech, chat replies, hb
# the only files the game lets a mod write (LuaManager.ALLOWED_FILE_EXTENSIONS, B42): any other name and Lua's
# getFileWriter returns nil without a word (zns_out.jsonl, 11-04). The 12-14 game patch dropped that list (its
# ModStorage refuses only program files: exe, bat, js, sh...) and moved the files (storage.py); these names work on both
GAME_WRITABLE = ("ini", "cfg", "txt", "log", "json")

MAX_LINE_BYTES = 4096           # longer lines are dropped unread, both directions
MAX_TEXT = 200                  # speech, memory text
MAX_ID = 64                     # npc ids, person keys, item names, topics
MAX_KIND = 32                   # memory/event kinds
DEFAULT_TIMEOUT_SEC = 5         # = ZNS.Config bridgeTimeoutSec
HB_INTERVAL_SEC = 1
TRIM_LINES = 400                # a writer rewrites its file once it holds more lines than this
PENDING_CAP = 300               # unacknowledged lines a writer keeps for the rewrite (oldest dropped past this)
TRIM_SHORT = 12                 # Python: once Lua has acknowledged every line, rewrite zns_in down to its head past this
                                # many lines (Lua re-reads old lines to reach new ones: a short file keeps that cheap)
MAX_NEED = 16                   # hb.need: NPCs we want a full snapshot of (we got only changes)

# Python must not drive reflexes: these come only from Lua's own reflex layer (brain part 2).
PYTHON_DENY = {"FLEE", "FIGHT", "DATE", "JOB", "RIDE_WITH"}   # a date needs the player to ask (ZNS_Dating), never
# the brain; JOB and RIDE_WITH only come from a player's deal (ZNS_Hiring) or car (ZNS_DriveLife)

LUA_TYPES = {"head", "hb", "snap", "event", "result", "chat", "lifeEnded", "danger", "dangerEnd", "boss", "bossEnd",
             "crow", "crowEnd", "bandit", "banditEnd",     # bandit*: 09.1's kinds (ALIAS: remove after Zombita 1.9.15)
             "defense", "colony", "crew", "squad", "gather",
             "ky",                                          # ky: NPCs learn each player (lane KNOWYOU, knowyou.py)
             "bossStand",                                   # a group meets a boss (lane PULSEBOSS, boss_stand.py)
             "social"}                                      # the social hour (Living World S2, social_life.py)
PY_TYPES = {"head", "hb", "intent", "fact", "rel", "say", "reply", "call"}
CALL_FNS = {"community", "opinion", "news", "rumor", "danger", "loyalty", "traffic", "catchup", "boss", "defense",
            "colony", "crow", "bandit", "crew", "grief", "squad", "gather", "learn", "bossStand", "social"}
DANGER_ENDS = {"fled", "hid", "fought", "hurt", "bitten", "downed"}   # = ZNS_Bridge B.CALLS: the only Lua entry points a call may reach
TONES = {"warm", "neutral", "rude"}      # reply.tone: how the player treated the NPC in that line
RESULT_STATUS = {"started", "done", "failed", "rejected", "replaced"}
# boss fights (mod API 1.6, boss.py, docs/BOSS_BRAIN_2026-12-06.md): how one ended (= ZNS_BossBrain BB.ENDS)
BOSS_ENDS = {"killed", "escaped", "timeout", "lost", "halt"}
MAX_BOSS_KEYS = 40              # a boss snapshot's top-level fields at most
# crow squads (mod API 1.9, crows.py, ZNS_CrowSquad): how one wave ended, and a snapshot's size
CROW_ENDS = {"won", "lost", "draw", "fled", "removed"}
MAX_CROW_KEYS = 32            # a squad snapshot's top-level fields at most
MAX_CROW_END_KEYS = 16
MAX_COLONY_KEYS = 6             # a settlement work line's d fields at most (colony S2: h, men, jobs)
MAX_CREW_KEYS = 8               # a crew line's d fields at most (L11 crews: kind, lead, friends, shore / npc, acts,
                                # rules, size, mode)
MAX_GATHER_KEYS = 8             # a gather line's d fields at most (L9 gatherings: kind, size, food, host, cands, inv)
MAX_GATHER_CANDS = 8            # candidates in one gather line at most (= ZNS_GatherGoalData.MAX_CANDS)
MAX_DEFENSE_KEYS = 12           # a red alert line's d fields at most (colony S3: cx, cy, kind, n, sx, sy, spots, men)
MAX_SQUAD_KEYS = 6              # a squad line's d fields at most (lane C: men, zs, need, cor)
MAX_KY_KEYS = 6                 # a ky line's d fields at most (KNOWYOU: c, w, o, vis / f, how / u / drop)
MAX_KY_OBS_KEYS = 16            # an observation's fields at most (= knowyou.OBS_KEYS)
MAX_SOCIAL_ROWS = 64            # a social line's p / who / e entries at most each (Living World S2, ZNS_SocialLife)

# type of every intent param name used in intents.DEFS
PARAM_KIND = {
    "x": "num", "y": "num", "z": "num", "fromX": "num", "fromY": "num", "seconds": "num", "count": "num",
    "fx": "num", "fy": "num", "h": "num",
    "who": "id", "target": "id", "topic": "id", "item": "id", "pace": "pace",
    "name": "id", "spot": "id", "key": "id", "kind": "id", "with": "id", "player": "id", "reason": "id", "gid": "idnum",
    "want": "want",
}
MAX_WANT = 4                    # = B.MAX_WANT: a LOOT's "want" (Pulse loot groups -> 0..1), at most this many
MAX_OFFERS = 6                  # = ZNS_Bridge B.MAX_OFFERS: advisers' ideas per question (ctx.offers, k = 1..6)
MAX_NEXT = 2                    # = B.MAX_NEXT: steps after the first in one answer


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def is_int(v):
    return is_num(v) and v == math.floor(v)


def is_str(v, cap):
    return isinstance(v, str) and 0 < len(v) <= cap


def encode(msg):
    """One line, no newline. Compact, ASCII only (non-ASCII text goes as \\uXXXX), no NaN/Infinity."""
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def decode(line):
    """Parse one line; None if it isn't a JSON object."""
    try:
        msg = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return msg if isinstance(msg, dict) else None


def is_want(v):
    """a LOOT's want list: {group: weight 0..1}, 1..MAX_WANT short names (the Pulse loot model's groups)"""
    if not isinstance(v, dict) or not 0 < len(v) <= MAX_WANT:
        return False
    return all(is_str(k, MAX_KIND) and is_num(x) and 0 <= x <= 1 for k, x in v.items())


def check_params(name, p):
    """Type checks on top of intents.check (which only checks presence)."""
    if not isinstance(p, dict):
        return False, "params not a table"
    for key, val in p.items():
        kind = PARAM_KIND.get(key)
        if kind is None:
            return False, "unknown param " + str(key)
        if kind == "num" and not is_num(val):
            return False, "param " + key + " not a number"
        if kind == "id" and not is_str(val, MAX_ID):
            return False, "param " + key + " not a short string"
        if kind == "idnum" and not (is_str(val, MAX_ID) or is_num(val)):
            return False, "param " + key + " not a short string or number"
        if kind == "pace" and not (isinstance(val, str) and val in intents.PACES):
            return False, "bad pace " + str(val)
        if kind == "want" and not is_want(val):
            return False, "param " + key + " not a want list"
    return True, None


def check_intent(it, now=None, from_python=True):
    """Everything Lua checks on an intent from the bridge: shape, intents.check, param types, deny list."""
    if not isinstance(it, dict):
        return False, "not a table"
    if not is_str(it.get("npc"), MAX_ID):
        return False, "npc"
    if not is_int(it.get("seq")) or it["seq"] < 1:
        return False, "seq"
    if not is_num(it.get("exp")):
        return False, "exp"
    if it.get("ask") is not None and not (is_int(it["ask"]) and it["ask"] >= 1):
        return False, "ask"
    if from_python and it.get("src") != "python":
        return False, "bridge intents must have src python"
    if not check_why(it.get("why")):
        return False, "why"
    if it.get("keep") is True:
        # a re-think's answer "carry on with what you're doing"
        if now is not None and now > it["exp"]:
            return False, "expired"
    elif it.get("offer") is not None:
        # "take adviser k's idea": Lua runs its own stored intent (its params are checked there)
        if not is_offer(it["offer"]):
            return False, "offer"
        if now is not None and now > it["exp"]:
            return False, "expired"
    else:
        ok, why = check_step(it.get("name"), it.get("p", {}), now, it)
        if not ok:
            return False, why
    nxt = it.get("next")
    if nxt is not None:
        if not isinstance(nxt, list) or len(nxt) > MAX_NEXT:
            return False, "next"
        for s in nxt:
            if not isinstance(s, dict):
                return False, "next"
            if s.get("offer") is not None:
                if not is_offer(s["offer"]):
                    return False, "next offer"
            else:
                ok, why = check_step(s.get("name"), s.get("p", {}), now)
                if not ok:
                    return False, "next: " + str(why)
    return True, None


def check_why(w):
    """An answer's reason: {"k": key (a dialogue situation why.<k>), "v": up to 4 short words or numbers}."""
    if w is None:
        return True
    if not isinstance(w, dict) or not is_str(w.get("k"), MAX_KIND):
        return False
    v = w.get("v")
    if v is None:
        return True
    return isinstance(v, dict) and len(v) <= 4 and all(
        is_str(k, MAX_KIND) and (is_str(x, MAX_ID) or is_num(x)) for k, x in v.items())


def flat_args(t, depth=0):
    """A call's args: up to 16 keys, short strings / numbers / booleans, one level of small lists or tables."""
    if isinstance(t, list):
        t = dict(enumerate(t, 1))
    if not isinstance(t, dict) or len(t) > 16:
        return False
    for k, v in t.items():
        if not (is_str(k, MAX_KIND) or (isinstance(k, int) and not isinstance(k, bool))):
            return False
        if isinstance(v, (dict, list)):
            if depth >= 1 or not flat_args(v, depth + 1):
                return False
        elif not (is_num(v) or isinstance(v, bool) or is_str(v, MAX_TEXT)):
            return False
    return True


def is_offer(v):
    return is_int(v) and 1 <= v <= MAX_OFFERS


# Lua's reasons for a "rejected" that say our answer came at the wrong moment, not that the NPC can't do it
# (ZNS_Bridge B.reject / ZNS_Brain): expired on the way, a newer answer was already taken, the question it answers is
# gone, a reflex or a player-led act is running, the adviser's idea it named is gone. They never ban the option
# (sweep 11-20 engine #9); every other reason ("no danger here now", "plan step: ...", "loop: ...") is a real no.
LATE_REJECTS = {"expired", "old seq", "planned on an older snapshot", "not the current question", "no such npc"}
LATE_REJECT_PREFIXES = ("busy with ", "no offer ")


def late_reject(why):
    """True if Lua's reason for a rejection is about timing, not about the option itself."""
    w = str(why or "")
    return w in LATE_REJECTS or w.startswith(LATE_REJECT_PREFIXES)


def check_step(name, p, now=None, it=None):
    """One step of the engine's own (an intent or a plan step): typed params, a known intent, never a reflex."""
    ok, why = check_params(name, p if p is not None else {})
    if not ok:
        return False, why
    probe = it if it is not None else {"name": name, "p": p or {}, "src": "python", "exp": now or 0}
    ok, why = intents.check(probe, now)
    if not ok:
        return False, why
    if name in PYTHON_DENY:
        return False, "reflex intent from python"
    return True, None


def _spot(v):
    return isinstance(v, dict) and is_num(v.get("x")) and is_num(v.get("y")) and (v.get("z") is None or is_num(v["z"]))


def check_ctx(ctx):
    """The planner input Lua's senses produce (see planner.py)."""
    if not isinstance(ctx, dict):
        return False, "ctx not a table"
    h = ctx.get("hour")
    if h is not None and not (is_num(h) and 0 <= h < 24):
        return False, "ctx.hour"
    if ctx.get("atHome") is not None and not isinstance(ctx["atHome"], bool):
        return False, "ctx.atHome"
    d = ctx.get("danger")
    if d is not None and not (is_num(d) and 0 <= d <= 1):
        return False, "ctx.danger"
    for key in ("loot", "freeHouse"):
        if ctx.get(key) is not None and not _spot(ctx[key]):
            return False, "ctx." + key
    f = ctx.get("friend")
    if f is not None and not (isinstance(f, dict) and is_str(f.get("who"), MAX_ID)):
        return False, "ctx.friend"
    ro = ctx.get("romance")
    if ro is not None and not isinstance(ro, dict):
        return False, "ctx.romance"
    j = ctx.get("jitter")
    if j is not None and not (is_num(j) and 0 <= j <= 1):
        return False, "ctx.jitter"
    al = ctx.get("allows")      # what this server has switched off, {"companions": false} (companion honesty 12-04)
    if al is not None and not (isinstance(al, dict) and all(isinstance(v, bool) for v in al.values())):
        return False, "ctx.allows"
    cf = ctx.get("compFull")    # players who can't take a companion now (stage 3, 12-05): a short list of names
    if cf is not None and not (isinstance(cf, list) and len(cf) <= 16 and all(is_str(w, MAX_ID) for w in cf)):
        return False, "ctx.compFull"
    ak = ctx.get("asked")       # their open question when a typed line wasn't one of its answers (typed answers 12-08)
    if ak is not None and not is_str(ak, MAX_TEXT):
        return False, "ctx.asked"
    offers = ctx.get("offers")
    if offers is not None:
        if not isinstance(offers, list) or len(offers) > MAX_OFFERS:
            return False, "ctx.offers"
        for o in offers:
            if not (isinstance(o, dict) and is_offer(o.get("k")) and is_str(o.get("name"), MAX_ID)):
                return False, "ctx.offers"
    r = ctx.get("routine")
    if r is not None:
        if not isinstance(r, dict):
            return False, "ctx.routine"
        for key in ("hobby", "chore"):
            t = r.get(key)
            if t is not None and not (isinstance(t, dict) and is_str(t.get("name"), MAX_ID)):
                return False, "ctx.routine." + key
        for key in ("bed", "guard"):
            t = r.get(key)
            if t is not None and not isinstance(t, dict):
                return False, "ctx.routine." + key
    return True, None


def check_snapshot_rec(rec):
    ok, why = schema.validate(rec)
    if not ok:
        return False, why
    for key in ("needs", "traits"):
        for k, v in rec[key].items():
            if not is_num(v):
                return False, key + "." + str(k)
    sup = rec.get("supplies")
    if sup is not None and not (isinstance(sup, dict) and all(is_num(v) for v in sup.values())):
        return False, "supplies"
    if rec.get("rel") is not None and not isinstance(rec["rel"], dict):
        return False, "rel"
    return True, None


def _envelope(msg, types):
    if not isinstance(msg, dict):
        return False, "not a table"
    if msg.get("v") != PROTO:
        return False, "proto " + str(msg.get("v"))
    if not (isinstance(msg.get("type"), str) and msg["type"] in types):
        return False, "type " + str(msg.get("type"))
    if msg["type"] == "head":
        if msg.get("from") not in ("lua", "python") or not is_str(msg.get("boot"), MAX_ID) or not is_int(msg.get("gen")):
            return False, "head"
        return True, None
    if not is_int(msg.get("n")) or msg["n"] < 1:
        return False, "n"
    return True, None


def check_from_python(msg, now=None):
    """A zns_in.txt line (what Lua accepts)."""
    ok, why = _envelope(msg, PY_TYPES)
    if not ok:
        return ok, why
    t = msg["type"]
    if t == "hb":
        if not is_num(msg.get("rt")):
            return False, "hb.rt"
        if msg.get("chat") is not None and not isinstance(msg["chat"], bool):
            return False, "hb.chat"
        for key in ("engine", "minMod", "build"):
            if msg.get(key) is not None and not is_str(msg[key], MAX_ID):
                return False, "hb." + key
        if msg.get("typed") is not None and not isinstance(msg["typed"], bool):
            return False, "hb.typed"
        if msg.get("ai") is not None and not is_str(msg["ai"], MAX_KIND):
            return False, "hb.ai"
        need = msg.get("need")
        if need is not None and not (isinstance(need, list) and len(need) <= MAX_NEED
                                     and all(is_str(n, MAX_ID) for n in need)):
            return False, "hb.need"
        return True, None
    if t == "intent":
        return check_intent(msg.get("it"), now, True)
    if t in ("fact", "rel", "say", "reply", "call") and not is_str(msg.get("npc"), MAX_ID):
        return False, "npc"
    if t == "call":
        if msg.get("fn") not in CALL_FNS or not flat_args(msg.get("args")):
            return False, "call"
        return True, None
    if t == "fact":
        if not is_str(msg.get("kind"), MAX_KIND) or not is_str(msg.get("text"), MAX_TEXT):
            return False, "fact"
        if msg.get("who") is not None and not is_str(msg["who"], MAX_ID):
            return False, "fact.who"
        if not is_num(msg.get("t")):
            return False, "fact.t"
    elif t == "rel":
        if not is_str(msg.get("who"), MAX_ID) or msg.get("field") not in schema.REL_FIELDS:
            return False, "rel"
        if not is_num(msg.get("delta")) or abs(msg["delta"]) > 200:
            return False, "rel.delta"
    elif t == "say":
        if not is_str(msg.get("text"), MAX_TEXT) or not is_num(msg.get("exp")):
            return False, "say"
        if now is not None and now > msg["exp"]:
            return False, "expired"
    elif t == "reply":
        said = is_str(msg.get("text"), MAX_TEXT) or is_str(msg.get("key"), MAX_ID) or msg.get("fallback") is True
        if not is_str(msg.get("who"), MAX_ID) or not is_int(msg.get("id")) or not said or not is_num(msg.get("exp")):
            return False, "reply"
        if msg.get("text") is not None and not is_str(msg["text"], MAX_TEXT):
            return False, "reply"
        if msg.get("vars") is not None and not check_why({"k": "v", "v": msg["vars"]}):
            return False, "reply.vars"
        if msg.get("tone") is not None and msg["tone"] not in TONES:
            return False, "reply.tone"
        if now is not None and now > msg["exp"]:
            return False, "expired"
    return True, None


def check_from_lua(msg):
    """A zns_out.txt line (what Python accepts)."""
    ok, why = _envelope(msg, LUA_TYPES)
    if not ok:
        return ok, why
    t = msg["type"]
    if t == "head":
        return True, None
    if not is_num(msg.get("gt")):
        return False, "gt"
    if t == "hb":
        return True, None
    if t == "lifeEnded":
        # a player's character died (ZNS_Legacy): the next one is a stranger to every NPC
        return (True, None) if is_str(msg.get("who"), MAX_ID) else (False, "lifeEnded.who")
    if t == "defense":
        # a red alert at a base (colony S3, ZNS_Defense): place its defenders. npc = "~def:<base id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "defense.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "defense.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_DEFENSE_KEYS):
            return False, "defense.d"
        return True, None
    if t == "ky":
        # NPCs learn each player (KNOWYOU, ZNS_KnowYou): an observation, a telling, a counter used or a squad's
        # buffer dropped. npc = "~ky"; knowyou.KnowYou.on_line checks the fields themselves
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "ky.npc"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_KY_KEYS and is_str(d.get("c"), MAX_ID)):
            return False, "ky.d"
        o = d.get("o")
        if o is not None and not (isinstance(o, dict) and len(o) <= MAX_KY_OBS_KEYS):
            return False, "ky.o"
        return True, None
    if t == "social":
        # the social hour (Living World S2, ZNS_SocialLife): presences, who they are, NPC to NPC deeds. npc = "~social";
        # social_life.SocialLife.on_line checks each entry itself
        if not is_str(msg.get("npc"), MAX_ID) or not is_int(msg.get("h")):
            return False, "social.h"
        for k in ("p", "who", "e"):
            v = msg.get(k)
            if v is not None and not (isinstance(v, list) and len(v) <= MAX_SOCIAL_ROWS):
                return False, "social." + k
        return True, None
    if t == "squad":
        # NPCs fighting zombies together (lane C, ZNS_FightSquad): who covers whom, hold or fall back. npc = "~sq:<id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "squad.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "squad.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_SQUAD_KEYS and isinstance(d.get("men"), list)):
            return False, "squad.d"
        return True, None
    if t == "bossStand":
        # a group of survivors / hostiles meets a boss (lane PULSEBOSS, ZNS_BossFight.askBrain). npc = "~bst:<boss id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "bossStand.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "bossStand.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= 4 and isinstance(d.get("g"), list) and len(d["g"]) <= 8):
            return False, "bossStand.d"
        return True, None
    if t == "gather":
        # gatherings with goals (L9, ZNS_GatherGoals): an NPC host's guests and focus. npc = "~gather:<host id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "gather.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "gather.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_GATHER_KEYS and isinstance(d.get("cands"), list)
                and len(d["cands"]) <= MAX_GATHER_CANDS):
            return False, "gather.d"
        return True, None
    if t == "crew":
        # crews and circles (L11, ZNS_Crews): an NPC starts a crew or is asked into one. npc = "~crew:<npc id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "crew.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "crew.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_CREW_KEYS and d.get("kind") in ("found", "join")):
            return False, "crew.d"
        return True, None
    if t == "colony":
        # a settlement's work board (colony S2, ZNS_SettleWork): who takes which job. npc = "~col:<settlement id>"
        if not is_str(msg.get("npc"), MAX_ID):
            return False, "colony.npc"
        if not (is_int(msg.get("aid")) and msg["aid"] >= 1):
            return False, "colony.aid"
        d = msg.get("d")
        if not (isinstance(d, dict) and len(d) <= MAX_COLONY_KEYS):
            return False, "colony.d"
        return True, None
    if t in ("crow", "crowEnd", "bandit", "banditEnd"):
        # a crow squad (ZNS_CrowSquad): a snapshot to plan, later how a wave ended. npc = the squad id ("~cs3")
        if not is_str(msg.get("npc"), MAX_ID):
            return False, t + ".npc"
        d = msg.get("d")
        if t in ("crow", "bandit"):
            if not (isinstance(d, dict) and len(d) <= MAX_CROW_KEYS):
                return False, "crow.d"
            if msg.get("ask") is not None and not (is_int(msg["ask"]) and msg["ask"] >= 1):
                return False, "crow.ask"
            return True, None
        if d is not None and not (isinstance(d, dict) and len(d) <= MAX_CROW_END_KEYS):
            return False, "crowEnd.d"
        return (True, None) if msg.get("how") in CROW_ENDS else (False, "crowEnd.how")
    if t in ("boss", "bossEnd"):
        # a boss fight another mod runs (ZNS_BossBrain): a snapshot to plan, later how it ended. npc = the boss's
        # memory key ("zombita.witch"), fid = this fight
        if not is_str(msg.get("npc"), MAX_ID) or not is_str(msg.get("fid"), MAX_ID):
            return False, t + ".npc"
        if t == "boss":
            d = msg.get("d")
            if not (isinstance(d, dict) and len(d) <= MAX_BOSS_KEYS):
                return False, "boss.d"
            if msg.get("ask") is not None and not (is_int(msg["ask"]) and msg["ask"] >= 1):
                return False, "boss.ask"
            return True, None
        return (True, None) if msg.get("how") in BOSS_ENDS else (False, "bossEnd.how")
    if t in ("danger", "dangerEnd"):
        # an NPC in danger (ZNS_DangerPlan): what it faces, and later how it went
        if not is_str(msg.get("npc"), MAX_ID):
            return False, t + ".npc"
        if t == "danger":
            d = msg.get("d")
            return (True, None) if isinstance(d, dict) and len(d) <= 24 else (False, "danger.d")
        if msg.get("how") not in DANGER_ENDS or not is_num(msg.get("x")) or not is_num(msg.get("y")):
            return False, "dangerEnd"
        return True, None
    if t == "snap":
        if msg.get("ask") is not None and not (is_int(msg["ask"]) and msg["ask"] >= 1):
            return False, "snap.ask"
        if msg.get("delta") is not None:
            # only what changed since the last full one: checked again once merged (brain)
            r = msg.get("rec")
            if msg["delta"] is not True or not isinstance(r, dict) or not is_str(r.get("id"), MAX_ID):
                return False, "snap.delta"
            return check_ctx(msg.get("ctx"))
        ok, why = check_snapshot_rec(msg.get("rec"))
        if not ok:
            return False, "rec " + why
        return check_ctx(msg.get("ctx"))
    if not is_str(msg.get("npc"), MAX_ID):
        return False, "npc"
    if t == "event":
        if not is_str(msg.get("kind"), MAX_KIND):
            return False, "event.kind"
        if msg.get("text") is not None and not isinstance(msg["text"], str):
            return False, "event.text"
    elif t == "result":
        if not isinstance(msg.get("status"), str) or msg["status"] not in RESULT_STATUS or not is_int(msg.get("seq")):
            return False, "result"
    elif t == "chat":
        if not is_str(msg.get("who"), MAX_ID) or not is_int(msg.get("id")) or not is_str(msg.get("text"), MAX_TEXT):
            return False, "chat"
        if msg.get("named") is not None and not isinstance(msg["named"], bool):
            return False, "chat.named"
        if msg.get("rec") is not None:
            ok, why = check_snapshot_rec(msg["rec"])
            if not ok:
                return False, "chat.rec " + why
        if msg.get("ctx") is not None:
            return check_ctx(msg["ctx"])
    return True, None
