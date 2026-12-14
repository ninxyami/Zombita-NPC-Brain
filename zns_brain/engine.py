"""One running NPC Brain engine: the lock, the bridge, the brain (with memory, thinking, language, optional Claude
modes), the loop. The command line (__main__.py), the tray window (tray.py) and a service all run this.

The loop idles when the game isn't writing: a check every IDLE_S seconds (a file size and our heartbeat) and nothing
else, so an engine that starts with Windows or with the server costs next to nothing while nobody plays.
"""

import logging
import os
import threading
import time

from . import llm
from . import protocol
from . import storage
from . import settings as S
from .brain import Brain
from .bridge import PythonBridge
from .chat import ChatService
from .guard import Guard, load_words
from .lock import EngineLock
from .memory import LEGACY_FILE, MemoryStore, path_for_world
from .priors import Priors

log = logging.getLogger("zns_brain")

# seconds between checks while the game isn't writing. Never more than the heartbeat (1 s): Lua hands the thinking
# back after 5 quiet seconds, so a 5 s idle beat made it flip between "went quiet" and "thinks now" (Nin 11-04)
IDLE_S = 1.0
QUIET_NOTE_S = 90            # this long with not one line from the game: one line in the log saying what to check
LOOP_ERROR_WAIT_S = (1, 5, 30)   # a loop turn that failed outside the brain's own guards: wait this, then go on


# what the Claude modes are doing, as one word: the log, the tray window and Lua's admin panel (hb.ai) say it
AI_WORDS = {
    "off": "Claude: off (the engine thinks on its own; no API calls)",
    "diary": "Living diary on: NPCs think over each day with Claude",
    "diary-nokey": "Living diary is on but has no API key: NPCs think without it",
    "diary-nolib": "Living diary is on but the anthropic package isn't installed: NPCs think without it",
    "live": "Live Claude on",
    "diary+live": "Living diary and live Claude on",
    "live-nokey": "Live Claude is on but has no API key: NPCs think without it",
    "diary+live-nokey": "Living diary and live Claude are on but have no API key: NPCs think without them",
    "live-nolib": "Live Claude is on but the anthropic package isn't installed",
    "diary+live-nolib": "Living diary and live Claude are on but the anthropic package isn't installed",
}
AI_SHORT = {"off": "off", "diary": "living diary on", "diary-nokey": "living diary (no key)",
            "diary-nolib": "living diary (no anthropic package)", "live": "live on", "diary+live": "diary + live on",
            "live-nokey": "live (no key)", "diary+live-nokey": "diary + live (no key)",
            "live-nolib": "live (no anthropic package)", "diary+live-nolib": "diary + live (no anthropic package)"}


def ai_state(st, claude):
    """off / diary / live / diary+live, with -nokey (no key: nothing runs, nothing imported) or -nolib."""
    modes = "+".join(m for m in ("diary", "live") if st.get(m))
    if not modes or claude is None:
        return "off"
    env = claude.env
    if not (env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN")):
        return modes + "-nokey"
    return modes if claude.available() else modes + "-nolib"


def default_dir():
    """Where the game writes the bridge files: the Zomboid folder in the user's home (Windows, Linux and Mac alike)."""
    return os.path.join(os.path.expanduser("~"), "Zomboid", "Lua")


def looks_like_game_dir(path):
    """A Zomboid/Lua folder the game uses (its parent has the game's own folders), or one with our files already (in
    it, or in its mod_storage/zombitanpcsystem twin: game builds from the 12-14 patch on, storage.py)."""
    if not os.path.isdir(path):
        return False
    if any(os.path.exists(os.path.join(d, protocol.OUT_FILE)) for d in storage.pair(path)):
        return True
    parent = os.path.dirname(os.path.abspath(path))
    return any(os.path.isdir(os.path.join(parent, d)) for d in ("Saves", "mods", "Logs", "Sandbox Presets"))


class Engine:
    def __init__(self, args):
        self.args = args
        self.stop = threading.Event()
        self.lock = None
        self.bridge = None
        self.brain = None
        self.started = None
        self.settings = {}
        self.world = None            # the world whose memory is open (Lua's head, ZNS_Bridge B.worldId)
        self.ledger = None           # the money ledger: one file and connection for every world
        self.loop_errors = 0         # loop turns in a row that failed outside the brain's own guards
        self.last_report = self.started_loop = None
        self.told_quiet = False
        self.failed = None           # the tray window's "Stopped: see zns_brain.log" (tray.work sets it)

    def open(self):
        """Lock, bridge, brain. Returns None when ready, or an exit code (2 = another engine has this folder and
        --once was given)."""
        a = self.args
        os.makedirs(a.dir, exist_ok=True)
        self.lock = EngineLock(a.dir)
        waited = False
        while not self.lock.acquire():
            if not waited:
                log.info("another NPC Brain engine is running for %s; waiting until it stops", a.dir)
                waited = True
            if a.once or self.stop.wait(IDLE_S):
                return 2
        self.bridge = PythonBridge(a.dir)
        live = {"on": True, "off": False}.get(a.ai_live)
        if live is None and a.provider is not None:
            live = a.provider == "anthropic"
        st = S.load(a.dir, a.config, {"diary": {"on": True, "off": False}.get(a.ai_diary), "live": live,
                                      "live_model": a.model})
        self.settings = st
        if a.planner_only:
            self.brain = Brain(self.bridge, seed=a.seed)
            log.info("planner only (layer 4)")
        else:
            if a.db is None:
                # one memory per world (sweep 11-20 #16): Lua's lines wait until the world its head names has its
                # memory open (check_world)
                self.bridge.tailer.world_check = True
            self.build_brain(None)
        log.info("brain up, boot %s, watching %s%s", self.bridge.boot, a.dir,
                 "" if self.bridge.folder == a.dir else " (bridge files in %s)" % self.bridge.folder)
        self.started = self.started_loop = self.last_report = time.monotonic()
        return None

    def memory_path(self, world):
        """--db if given (one file, whatever the world), else this world's file in --dir (memory.path_for_world)."""
        a = self.args
        if a.db is not None:
            return a.db
        return path_for_world(a.dir, world)

    def build_brain(self, world):
        """The brain with this world's memory, the shared money ledger (opened once) and the Claude modes."""
        a, st = self.args, self.settings
        mem = MemoryStore(self.memory_path(world))
        if world is not None and mem.claim_world(world):
            log.info("memory %s now belongs to world %s", mem.path, world)
        self.world = world
        ledger = claude = None
        if S.any_ai(st):
            from . import ai, ai_budget
            if self.ledger is None:
                # its own file and connection: the live-mode worker threads use it too (sweep 11-20 #17), and one
                # for every world, so a new save never resets the caps
                self.ledger = ai_budget.Ledger(os.path.join(a.dir, ai_budget.SPEND_FILE), st)
                self.ledger.adopt(a.db if a.db is not None else os.path.join(a.dir, LEGACY_FILE))
            ledger = self.ledger
            claude = ai.Claude(st, ledger, os.environ)
        prov = llm.make("anthropic" if st["live"] else "off", st["live_model"], ledger)
        chat = ChatService(prov, mem, guard=Guard(load_words(a.guard_words)), budget_s=a.budget,
                           max_calls_per_hour=a.max_calls)
        brain = Brain(self.bridge, seed=a.seed, memory=mem, chat=chat, life_on=not a.no_life,
                      priors=Priors.load(enabled=st["pulse_priors"]))
        if brain.learning is not None:
            brain.learning.enabled = bool(st.get("npc_learning", True))
        if claude is not None:
            diary = ai.Diary(mem, brain.mind, claude, st,
                             send_fact=lambda n, k, t, w: brain.fact(n, k, t, w)) if st["diary"] else None
            brain.attach_ai(claude, ai.Jobs(), st, diary)
        self.brain = brain
        log.info("memory %s %s", mem.path, mem.stats())
        self.ai_state = ai_state(st, claude)
        self.bridge.ai_state = self.ai_state
        if claude is None:
            log.info("Claude: off (the engine thinks on its own; no API calls)")
        elif self.ai_state.endswith("nokey"):
            log.info(AI_WORDS[self.ai_state])
        elif self.ai_state.endswith("nolib"):
            log.info(AI_WORDS[self.ai_state] + " (pip install anthropic)")
        else:
            log.info("Claude: diary %s, live %s, caps $%.2f a day / $%.2f a month",
                     "ON" if st["diary"] else "off", "ON" if st["live"] else "off",
                     st["cap_day_usd"], st["cap_month_usd"])
        log.info("typed talk: %s", ("in its own words (%s)" % getattr(prov, "model", "-")) if chat.available()
                 else "the engine's language layer + Nin's lines (no model)")

    def check_world(self):
        """Lua's head names another world (a save loaded, a wiped server): that world's memory and a fresh brain
        (what the last one knew about NPCs belonged to the other world). True if it switched."""
        ch = self.bridge.world_change()
        if ch is None:
            return False
        world = ch[0]
        mem = self.brain.mem if self.brain is not None else None
        if mem is not None and os.path.abspath(self.memory_path(world)) == os.path.abspath(mem.path):
            # the same file (the shared one this world keeps, or --db): no need to start over
            if world is not None and mem.claim_world(world):
                log.info("memory %s now belongs to world %s", mem.path, world)
            self.world = world
        else:
            log.info("the game runs world %s: its own memory", world if world is not None else "(no id: an older mod)")
            self.close_brain()
            self.build_brain(world)
        self.bridge.accept_world(world)
        return True

    def status(self):
        """For the tray window: waiting / thinking, how many NPCs, Claude on or off."""
        if self.failed:
            return {"state": "failed", "why": self.failed}
        if self.bridge is None:
            return {"state": "starting"}
        alive = self.bridge.lua_alive()
        b = self.brain
        return {"state": "thinking" if alive else "waiting", "npcs": len(b.snaps) if b is not None else 0,
                "claude": AI_SHORT.get(getattr(self, "ai_state", "off"), "off"), "dir": self.args.dir}

    def run(self):
        """The loop, until stop is set (or once with --once). Returns the exit code. A turn that fails is logged with
        its traceback and the loop goes on after a short wait (sweep 11-20 #16: one error ended the engine)."""
        a = self.args
        self.last_report = self.started_loop = time.monotonic()
        self.told_quiet = False
        try:
            while not self.stop.is_set():
                try:
                    self.turn()
                    self.loop_errors = 0
                except Exception:
                    self.loop_errors += 1
                    wait = LOOP_ERROR_WAIT_S[min(self.loop_errors, len(LOOP_ERROR_WAIT_S)) - 1]
                    log.exception("engine loop turn failed (%d in a row); going on in %d s", self.loop_errors, wait)
                    if a.once:
                        return 1
                    self.stop.wait(wait)
                    continue
                if a.once:
                    return 0
                self.stop.wait(a.interval if self.bridge.lua_alive() else IDLE_S)
            return 0
        finally:
            self.close()

    def turn(self):
        """One loop turn: the brain's step, the world check, the log notes."""
        a = self.args
        for it in self.brain.step():
            log.info("intent %s %s %s seq %s", it["npc"], it["name"], it["p"], it["seq"])
        if self.bridge.tailer.world_check:
            self.check_world()
        if not self.told_quiet and self.bridge.last_lua is None and \
                time.monotonic() - self.started_loop > QUIET_NOTE_S:
            # the one thing a person can check: is the game writing its side at all?
            self.told_quiet = True
            log.info("nothing from the game yet in %s: load a save with the NPC System mod on and the "
                     "sandbox option \"Use the NPC Brain engine\" on; this window keeps waiting",
                     " or ".join(os.path.join(d, protocol.OUT_FILE) for d in storage.pair(a.dir)))
        if time.monotonic() - self.last_report > 600:
            self.last_report = time.monotonic()
            log.info("alive: lua %s, sent %s, bad lines from lua %d, errors caught %d%s",
                     "live" if self.bridge.lua_alive() else "QUIET", self.brain.out,
                     self.bridge.rejected + self.bridge.tailer.bad, getattr(self.brain, "errors", 0),
                     (", Pulse priors changed %s" % self.brain.priors.changed)
                     if getattr(self.brain, "priors", None) is not None and self.brain.priors.on else "")

    def close_brain(self):
        b = self.brain
        if b is not None:
            if b.chat is not None:
                b.chat.close()
            if b.jobs is not None:
                b.jobs.close()
            if b.mem is not None:
                b.mem.close()
            self.brain = None

    def close(self):
        self.close_brain()
        if self.ledger is not None:
            self.ledger.close()
            self.ledger = None
        if self.lock is not None:
            self.lock.release()
            self.lock = None
