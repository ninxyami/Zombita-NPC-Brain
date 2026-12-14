"""The Python end of the file bridge. Contract: docs/PYTHON_BRIDGE_2026-10-22.md.

Rules from the 1.8.31 tick-cost bug and the 10-20 ModData outage:
- append-only lines, one JSON object each; one writer per file
- the reader keeps a pointer (here a byte offset) and only reads what is new, plus the short head line
- the writer trims: once its file holds TRIM_LINES lines it rewrites it as a new generation holding only what the
  other side has not acknowledged yet
- nothing ever goes into one big ModData string
"""

import collections
import logging
import os
import secrets
import time

from . import build_stamp, intents, protocol, storage

log = logging.getLogger("zns_brain")
GT_BACK_S = 3600       # game time this far behind what Lua told us before: another save, or a restored backup

READ_CHUNK = 1 << 20   # most we read from the other file in one poll


def new_boot(prefix):
    return "%s-%d-%s" % (prefix, int(time.time()), secrets.token_hex(3))


class JsonlWriter:
    """Single writer of one .jsonl file. First line of every generation is a head: {v, type:"head", from, boot, gen}.
    Every other line gets {v, n} with n counting up from 1 for this boot (never reset by a trim)."""

    def __init__(self, path, who, boot=None, trim_lines=protocol.TRIM_LINES, pending_cap=protocol.PENDING_CAP):
        self.path = path
        self.who = who
        self.boot = boot or new_boot(who)
        self.trim_lines = trim_lines
        self.pending_cap = pending_cap
        self.gen = 0
        self.n = 0
        self.lines = 0                  # lines after the head in the current file
        self.pending = collections.deque()   # (n, line) not yet acknowledged by the reader
        self.acked = 0
        self.dropped = 0                # unacked lines dropped because pending hit its cap
        self.need_rewrite = True        # the first write starts a fresh generation (old boot's lines are stale)

    def head(self, gen):
        return protocol.encode({"v": protocol.PROTO, "type": "head", "from": self.who, "boot": self.boot, "gen": gen})

    def rewrite(self):
        """New generation: head + every unacknowledged line. Atomic replace; on Windows it fails while the game has
        the file open, so we just try again on the next write or maintain()."""
        gen = self.gen + 1
        body = [self.head(gen)] + [line for _, line in self.pending]
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="ascii", newline="\n") as f:
                f.write("\n".join(body) + "\n")
            os.replace(tmp, self.path)
        except OSError:
            self.need_rewrite = True
            return False
        self.gen = gen
        self.lines = len(self.pending)
        self.need_rewrite = False
        return True

    def write(self, msg, replay=True):
        """Append one message; returns its n. Raises ValueError if the line is too long (never sent half).
        replay=False (heartbeats): not kept for a trim to repeat (the next one replaces it), so the file can shrink
        back to its head as soon as the reader has the rest."""
        msg = dict(msg)
        msg["v"] = protocol.PROTO
        msg["n"] = self.n + 1
        line = protocol.encode(msg)
        if len(line) > protocol.MAX_LINE_BYTES:   # ASCII only, so chars == bytes
            raise ValueError("bridge line over %d bytes (%s)" % (protocol.MAX_LINE_BYTES, msg.get("type")))
        self.n += 1
        if replay:
            self.pending.append((self.n, line))
        while len(self.pending) > self.pending_cap:
            self.pending.popleft()
            self.dropped += 1
        if self.need_rewrite or not os.path.exists(self.path) or self.lines + 1 > self.trim_lines:
            if self.rewrite():
                if replay:
                    return self.n      # it was in pending: the rewrite wrote it
            elif self.gen == 0 or not os.path.exists(self.path):
                return self.n          # no head of ours there yet: stays pending, goes out with the next rewrite
        try:
            with open(self.path, "a", encoding="ascii", newline="\n") as f:
                f.write(line + "\n")    # one write call: the reader never sees two half lines
            self.lines += 1
        except OSError:
            self.need_rewrite = True
        return self.n

    def ack(self, n):
        """The reader has everything up to n: those lines need not survive the next trim."""
        if n > self.acked:
            self.acked = n
        while self.pending and self.pending[0][0] <= self.acked:
            self.pending.popleft()

    def maintain(self, short=None):
        """Rewrite when due; with `short`, also once the reader has everything and the file holds more than `short`
        lines (back to just the head, so the reader's skip past old lines stays a handful)."""
        if self.need_rewrite or self.lines > self.trim_lines:
            self.rewrite()
        elif short is not None and not self.pending and self.lines > short:
            self.rewrite()


class JsonlTailer:
    """Reader of the other side's .jsonl. Keeps a byte offset; each poll reads the head line (to spot a trim or a new
    boot) and then only the bytes after the offset. A last line without its newline is left for the next poll."""

    def __init__(self, path, max_line_bytes=protocol.MAX_LINE_BYTES, check=None):
        self.path = path
        # check(msg) -> (ok, why): only a line that passes may move last_n. One line with a wild n (a writer bug, a
        # line spliced at a crash) used to set last_n past every real line, and the reader dropped everything as
        # "already seen" until the other side's next boot (engine audit 11-27, the sim's chaos run). Lines that
        # fail are still returned, for the caller to count
        self.check = check
        self.max_line = max_line_bytes
        self.key = None      # (boot, gen) of the generation we are reading
        self.boot = None
        self.offset = 0
        self.last_n = 0      # highest n consumed for self.boot
        self.bad = 0         # lines dropped as unreadable or too long
        self.skipping = False
        self.head = None     # the other side's latest head line (Lua's carries mod, protos, intents, world)
        # the world check (the engine turns it on): a head naming another world than `world` holds every line
        # unread (new_world says which) until the engine has opened that world's memory and accepts it
        self.world_check = False
        self.world = None
        self.new_world = None

    def poll(self):
        """New messages since the last poll, oldest first (dicts; not yet validated)."""
        try:
            f = open(self.path, "rb")
        except OSError:
            return []
        with f:
            first = f.readline(self.max_line + 2)
            if not first.endswith(b"\n"):
                return []                       # empty, or the writer is mid-rewrite: next poll
            head = protocol.decode(first.decode("ascii", "replace"))
            if head is None or head.get("type") != "head":
                self.bad += 1
                return []
            self.head = head
            if self.world_check:
                w = head.get("world") if protocol.is_str(head.get("world"), protocol.MAX_ID) else None
                if w != self.world:
                    self.new_world = (w,)
                    return []
            key = (head.get("boot"), head.get("gen"))
            size = os.fstat(f.fileno()).st_size
            if key != self.key or size < self.offset:
                if head.get("boot") != self.boot:
                    self.boot = head.get("boot")
                    self.last_n = 0             # new writer session: its n starts again at 1
                self.key = key
                self.offset = len(first)        # a trimmed file repeats unacked lines; n dedupes them
                self.skipping = False
            f.seek(self.offset)
            data = f.read(READ_CHUNK)
        end = data.rfind(b"\n")
        if end < 0:
            if len(data) > self.max_line:      # a monster line with no end in sight: skip past it
                self.offset += len(data)
                self.skipping = True
            return []
        self.offset += end + 1
        out = []
        for raw in data[:end].split(b"\n"):
            if self.skipping:
                self.skipping = False
                self.bad += 1
                continue
            raw = raw.rstrip(b"\r")
            if not raw:
                continue
            if len(raw) > self.max_line:
                self.bad += 1
                continue
            msg = protocol.decode(raw.decode("utf-8", "replace"))
            if msg is None:
                self.bad += 1
                continue
            n = msg.get("n")
            if protocol.is_int(n):
                if n <= self.last_n:
                    continue                    # already seen (repeated by a trim)
                if self.check is None or self.check(msg)[0]:
                    self.last_n = n
            out.append(msg)
        return out


class PythonBridge:
    """Python side: reads zns_out.txt (from Lua), writes zns_in.txt (to Lua).

    Both files live in the folder the game writes zns_out.txt in (storage.pick): Zomboid/Lua on older game builds,
    Zomboid/mod_storage/zombitanpcsystem since the 12-14 game patch. `folder` is that folder; follow() moves both files
    when the game moves (looked at every storage.FOLLOW_S real seconds, from tick()).

    `clock()` is real seconds (monotonic) for heartbeats and liveness. Game time ("gt", game seconds) only comes from
    Lua's lines; intent expiry is in game seconds, so nothing is sent before the first Lua line has told us the time.
    """

    def __init__(self, lua_dir, timeout=protocol.DEFAULT_TIMEOUT_SEC, hb_interval=protocol.HB_INTERVAL_SEC,
                 clock=time.monotonic, boot=None, trim_lines=protocol.TRIM_LINES):
        self.lua_dir = lua_dir   # the engine's folder, --dir (Zomboid/Lua: the Zombita social feed lives there)
        self.folder = storage.pick(lua_dir)     # where the bridge files are (the game patch, storage.py)
        self.writer = JsonlWriter(os.path.join(self.folder, protocol.IN_FILE), "python", boot, trim_lines)
        self.tailer = JsonlTailer(os.path.join(self.folder, protocol.OUT_FILE), check=protocol.check_from_lua)
        self.last_follow = None  # clock() of the last look at which folder the game writes
        self.moves = 0           # times the bridge followed the game to the other folder
        self.timeout = timeout
        self.hb_interval = hb_interval
        self.clock = clock
        self.last_hb = None
        self.last_lua = None     # clock() when a valid Lua line last arrived
        self.gt = None           # latest game time Lua told us
        self.seq = {}            # npc -> last intent seq sent this boot
        self.rejected = 0        # Lua lines that failed check_from_lua
        self.last_reject = None
        self.chat_ready = None   # True/False goes out on every hb ("chat"): Lua shows "Say something..." only on True
        self.need_full = set()   # NPCs we got only changes for: hb.need asks Lua for a full snapshot
        self.typed_ready = False  # hb.typed: we understand typed talk without a model (language.py)
        self.ai_state = None      # hb.ai: what the Claude modes do (engine.ai_state), shown in Lua's admin panel
        self.decides = []         # hb.decide: questions of other systems we answer (["community"])

    @property
    def boot(self):
        return self.writer.boot

    def lua_alive(self):
        return self.last_lua is not None and self.clock() - self.last_lua <= self.timeout

    @property
    def lua_mod(self):
        """The mod version Lua's head names (None before the first head, or an older mod)."""
        h = self.tailer.head or {}
        return h.get("mod") if protocol.is_str(h.get("mod"), protocol.MAX_ID) else None

    @property
    def lua_world(self):
        """The world id Lua's head names (ZNS_Bridge B.worldId), or None (before the first head, or an older mod)."""
        w = (self.tailer.head or {}).get("world")
        return w if protocol.is_str(w, protocol.MAX_ID) else None

    def world_change(self):
        """(world,) when Lua's head names another world than the one accepted (lines are held meanwhile), else None."""
        return self.tailer.new_world

    def accept_world(self, world):
        """The engine has that world's memory open: read on."""
        self.tailer.world = world
        self.tailer.new_world = None
        self.gt = None                       # its clock, not the last world's

    @property
    def lua_intents(self):
        """Intent names the installed mod knows (its head), or None when it didn't say: then send any we know."""
        names = (self.tailer.head or {}).get("intents")
        if isinstance(names, list) and names and all(isinstance(n, str) for n in names):
            return set(names)
        return None

    def poll(self):
        """Read Lua's new lines, handle heartbeats/acks, return the rest (snap / event / result), validated."""
        out = []
        for msg in self.tailer.poll():
            ok, why = protocol.check_from_lua(msg)
            if not ok:
                self.rejected += 1
                self.last_reject = why
                continue
            self.last_lua = self.clock()
            if msg.get("gt") is not None:
                if self.gt is not None and protocol.is_num(msg["gt"]) and msg["gt"] < self.gt - GT_BACK_S:
                    log.warning("game time went back %.1f game hours (another save, or a backup put back?): what "
                                "the engine remembers from later may not fit this world", (self.gt - msg["gt"]) / 3600)
                self.gt = msg["gt"]
            if msg["type"] == "hb":
                if msg.get("ackBoot") == self.writer.boot and protocol.is_int(msg.get("ack")):
                    self.writer.ack(msg["ack"])
                continue
            out.append(msg)
        return out

    def follow(self, force=False):
        """Every storage.FOLLOW_S: when the game now writes zns_out.txt in the other folder of the pair (a game update
        moved the mod's files), read it there and write zns_in.txt there too. True when it moved."""
        now = self.clock()
        if not force and self.last_follow is not None and now - self.last_follow < storage.FOLLOW_S:
            return False
        self.last_follow = now
        folder = storage.pick(self.lua_dir, self.folder)
        if os.path.abspath(folder) == os.path.abspath(self.folder):
            return False
        log.info("the game writes its bridge file in %s now (was %s): the bridge follows", folder, self.folder)
        self.folder = folder
        self.moves += 1
        # the reader starts that file from its head (n still drops lines it has seen from the same Lua boot); the
        # writer starts a new generation there with every line Lua hasn't acknowledged (Lua re-reads a new gen)
        self.tailer.path = os.path.join(folder, protocol.OUT_FILE)
        self.tailer.key = None
        self.tailer.offset = 0
        self.tailer.skipping = False
        self.writer.path = os.path.join(folder, protocol.IN_FILE)
        self.writer.need_rewrite = True
        return True

    def tick(self):
        """Heartbeat when due (it also carries our ack of Lua's lines) and finish any pending trim."""
        self.follow()
        now = self.clock()
        if self.last_hb is None or now - self.last_hb >= self.hb_interval:
            self.last_hb = now
            hb = {"type": "hb", "rt": int(time.time() * 1000), "ack": self.tailer.last_n, "ackBoot": self.tailer.boot,
                  "engine": protocol.ENGINE_VERSION, "protos": protocol.PROTOS, "minMod": protocol.MIN_MOD,
                  "build": build_stamp.MOD_BUILD}      # the mod build it was made from (the version check, build 20)
            if self.chat_ready is not None:
                hb["chat"] = bool(self.chat_ready)
            if self.need_full:
                hb["need"] = sorted(self.need_full)[:protocol.MAX_NEED]
            if self.typed_ready:
                hb["typed"] = True
            if self.ai_state:
                hb["ai"] = self.ai_state
            if self.decides:
                hb["decide"] = list(self.decides)
            self.writer.maintain(protocol.TRIM_SHORT)
            self.writer.write(hb, replay=False)
        else:
            self.writer.maintain(protocol.TRIM_SHORT)

    def send_intent(self, npc, name, params=None, ttl=120, rev=None, ask=None, offer=None, next_steps=None,
                    keep=False, why=None):
        """Queue an intent for Lua. Returns the intent, or raises ValueError if Lua would drop it anyway.
        rev = the record revision the decision was made from (the snapshot's rec.rev): Lua refuses an EAT / DRINK /
        COOK planned from an older revision (ZNS_Bridge B.REV_CHECKED).
        ask = the question number this answers (the snapshot's ask): Lua only runs the answer to an NPC's current
        question (one thinker per decision).
        offer = take adviser k's idea (ctx.offers[k]) instead of an intent of our own: Lua runs its own stored intent.
        keep = the answer to a re-think (ctx.rethink): carry on with what you're doing.
        why = {"k": reason key, "v": {up to 4 short values}}: Lua shows Nin's line why.<k> as the reason.
        next_steps = up to protocol.MAX_NEXT more steps, each {"name", "p"} or {"offer": k}: Lua starts them one after
        the other without asking (a short plan); a failed step ends the plan and Lua asks again."""
        if self.gt is None:
            raise ValueError("no game time from Lua yet")
        known = self.lua_intents
        names = ([] if (offer is not None or keep) else [name]) + \
            [s.get("name") for s in (next_steps or []) if s.get("offer") is None]
        for n in names:
            if known is not None and n not in known:
                raise ValueError("intent refused: the installed mod has no " + str(n))
        seq = self.seq.get(npc, 0) + 1
        it = intents.make(npc, name, {k: v for k, v in (params or {}).items() if v is not None},
                          "python", self.gt, ttl, seq)
        if isinstance(rev, int) and not isinstance(rev, bool):
            it["rev"] = rev
        if isinstance(ask, int) and not isinstance(ask, bool) and ask >= 1:
            it["ask"] = ask
        if why is not None:
            it["why"] = why
        if keep:
            it["keep"] = True
            it["p"] = {}
        elif offer is not None:
            it["offer"] = offer
            it["p"] = {}
        if next_steps:
            it["next"] = [dict(s) for s in next_steps]
        ok, why = protocol.check_intent(it, self.gt)
        if not ok:
            raise ValueError("intent refused: " + why)
        self.seq[npc] = seq
        self.writer.write({"type": "intent", "it": it})
        return it

    def send_fact(self, npc, kind, text, who=None):
        # t in game HOURS: Lua's memory ring keeps hours (ZNS.Schema.remember is called with gameH() everywhere), and
        # its readers count in hours: the diary's day (ZNS_Diary: t / 24), "how recent" (ZNS_Talk.recent), "when"
        # in news talk, the mod API's h. In game seconds (before 11-27) an engine fact never showed in the diary
        # and counted as "recent" for good (engine audit 11-27)
        t = round(self.gt / 3600.0, 3) if self.gt is not None else 0
        msg = {"type": "fact", "npc": npc, "t": t, "kind": kind, "text": text}
        if who is not None:
            msg["who"] = who
        return self._send(msg)

    def send_rel(self, npc, who, field, delta):
        return self._send({"type": "rel", "npc": npc, "who": who, "field": field, "delta": delta})

    def send_say(self, npc, text, ttl=60):
        if self.gt is None:
            raise ValueError("no game time from Lua yet")
        return self._send({"type": "say", "npc": npc, "text": text, "exp": self.gt + ttl})

    def send_reply(self, npc, who, chat_id, text=None, tone=None, ttl=1800, key=None, vars=None, fallback=False):
        """The NPC's answer to a typed `chat` line: its own words (text, a model), one of Nin's lines (key + vars,
        the language layer), or fallback = let Lua's matcher answer from the dialogue files. ttl is GAME seconds: at
        the default speed (1 real hour = 1 game day) 1800 is about 75 real seconds; Lua also drops it after its own
        wait."""
        if self.gt is None:
            raise ValueError("no game time from Lua yet")
        msg = {"type": "reply", "npc": npc, "who": who, "id": chat_id, "exp": self.gt + ttl}
        if text is not None:
            msg["text"] = text
        if key is not None:
            msg["key"] = key
            if vars:
                msg["vars"] = vars
        if fallback:
            msg["fallback"] = True
        if tone in protocol.TONES and tone != "neutral":
            msg["tone"] = tone
        return self._send(msg)

    def send_call(self, npc, fn, args):
        """Run one of Lua's engine entry points (protocol.CALL_FNS: community, opinion, news) with these args."""
        return self._send({"type": "call", "npc": npc, "fn": fn, "args": args})

    def _send(self, msg):
        probe = dict(msg, v=protocol.PROTO, n=self.writer.n + 1)
        ok, why = protocol.check_from_python(probe, self.gt)
        if not ok:
            raise ValueError("message refused: " + why)
        return self.writer.write(msg)
