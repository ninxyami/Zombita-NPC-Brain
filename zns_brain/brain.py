"""The big brain's loop: read Lua's lines, think, answer through the bridge. Layers:

4 daily plan     planner.py (the line-for-line port of ZNS_Planner.lua), on every snapshot that needs a decision
5 long memory    memory.py: every event, chat line and life choice in SQLite; forgetting once a game hour;
                 highlights back to Lua's 16-slot ring as `fact` lines (rate limited)
6 relationships  relations.py: grudges, gratitude, first impressions on top of Lua's deeds, as `rel` lines
  + talk         chat.py: free AI conversation (`chat` in, `reply` out), off when no provider is configured
7 life choices   life.py: move out, leave the area, pair up, join a group, join a player, as ordinary intents

Layers 5-7 are optional: Brain(bridge) alone is the layer-4 planner exactly as before (the parity tests use that).
No hookup to the Zombita bot / ai.py.

One thinker per decision (docs/PYTHON_THINKS_PLAN_2026-11-03.md): Lua asks with a numbered snapshot (`ask`) when an
NPC needs a decision, and only the answer to that question runs. So the brain answers each question once, echoing
its number, and never re-plans on a timer or on a result: a snapshot without `ask` only updates what it knows.
"""

import logging
import random

from . import intents, life, planner, protocol, relations
from . import turn_budget
from .community import Community
from .language import Language
from .offscreen import OffScreen, World
from .danger import DangerBrain, DefensePlanner, SquadPlanner
from .colony import ColonyPlanner
from .crews import CrewPlanner
from .grief import GriefBrain
from .gatherings import GatherPlanner
from .boss import BossBrain
from .crows import CrowBrain
from .boss_stand import BossStandBrain
from .priors import Priors
from .social_feed import SocialFeed, day_of, is_player_name
from .research import Research
from .social_life import SocialLife
from .learning import Learning
from .knowyou import KnowYou
from .mind import Mind
from . import mind as mind_mod
from . import memory as M

log = logging.getLogger("zns_brain")

REFLEX_PRIO = 8          # Lua's reflexes (HIDE/FLEE/FIGHT) own the NPC while one of these runs
REFUSED_S = 30           # real seconds an intent Lua refused for an NPC isn't offered to it again (the first time)
REFUSED_MAX_S = 600      # ...doubling on each repeat of the same refusal while the facts stay the same, up to this
# refusals Lua's answer to can't change until the facts do: held the longest at once. "no danger here now" = Lua's
# own senses see no zombie, and what the engine saw was the scare fading (ctx.danger = max(live, alarm), ZNS_Senses):
# the alarm only falls, so asking again before a new scare only gets the same no (Nin 11-16: every 30 s)
REFUSED_HOLD = {"no danger here now": REFUSED_MAX_S}
DANGER_RISE = 0.05       # ctx.danger this much over what it was when Lua said no = a new scare: the facts changed
SENT_KEPT = 32           # intents per NPC remembered (seq -> what and when) to tell our refusals from old ones
REV_FACTS = {"EAT", "DRINK", "COOK"}   # refused as "stale": a new record revision is a new fact (ZNS_Bridge)
FORGET_EVERY_S = 3600    # game seconds between forgetting passes
FACTS_PER_DAY = 6        # fact lines per NPC per game day (Lua's ring holds 16: never flood it)
RETURN_H = 24            # a person back after this many game hours gets a "they're back" memory
CRITICAL_NEED = 20       # a need under this (0 = desperate, 100 = fine) beats the advisers' ideas
URGENT_DANGER = 0.5      # danger at or over this: our own choice (hide, go home), not a visit or a hangout
ERROR_LOG_EVERY = 100    # a handler error that keeps happening: its traceback again every this many times
ALARM_FADE_H = 1         # = ZNS_Senses Se.ALARM_FADE_H: the scare in ctx.danger fades to 0 over this many game hours
ALARM_SLACK = 0.03       # ctx.danger within this of the fading alarm = all of it is the alarm (rounding, a tick late)
LUA_HIDE_LIVE = 0.2      # = ZNS_Brain.decideEngine: an engine HIDE runs only with live danger over this
LIVE_DANGER_S = 45       # game s: a danger line that saw a zombie counts as live danger this long (Lua: every ~33 s)
JUDGED_KEEP = 2000       # live mode's remembered close calls: past this, all but today's go
SEND_ALTS = 3            # the bridge won't take the best option: this many next best ones are tried (send_choice)


class Brain:
    def __init__(self, bridge, seed=None, replan_game_sec=60, ttl=120, memory=None, chat=None, life_on=None,
                 priors=None):
        self.bridge = bridge
        self.rng = random.Random(seed)
        self.ttl = ttl
        self.mem = memory
        self.chat = chat
        self.life_on = (memory is not None) if life_on is None else (life_on and memory is not None)
        # the engine's own thinking (mind.py): needs the memory store (its tables live in the same file)
        self.mind = Mind(memory) if memory is not None else None
        # typed talk without a model (language.py): notes, memory questions, requests into promises, tone
        self.lang = Language(memory, self.mind) if memory is not None else None
        bridge.typed_ready = self.lang is not None
        # F8 communities: the engine answers the towns' questions (join, lead, expel...) with what members think
        self.community = Community(self.mind) if self.mind is not None else None
        bridge.decides = ["community"] if self.community is not None else []
        # loyalty from real feelings (relations.Loyalty, 11-27): "will you wait for me", companions who clash, groups
        # pulled toward their people (Lua asks with "loyalty" events; answers are the bridge call "loyalty")
        self.loyal = relations.Loyalty(memory, self.mind, self.community) if self.mind is not None else None
        # F3 off-screen: far NPCs with no body ask with ctx.far; the answer is an off-screen big step (offscreen.py)
        self.off = OffScreen(self.mind) if self.mind is not None else None
        # the world, not one NPC (offscreen.World, 11-28): far traffic on the road graph (build 22) and the sleep
        # catch-up (beyond-idea 6); events traffic / roads / catchup in, calls "traffic" / "catchup" out
        self.world = World(self.off) if self.off is not None else None
        if self.world is not None:
            bridge.decides = list(bridge.decides) + ["traffic", "catchup"]   # hb.decide: Lua only asks us then
        # danger plans (danger.py): an NPC in danger gets a plan its reflexes follow for a few seconds
        self.danger = DangerBrain(self.mind) if self.mind is not None else None
        # boss tactics (boss.py, mod API 1.6): another mod's boss fight (Zombita's Witch) gets a plan every snapshot;
        # its memory of the players lives in the same file. Lua only asks once our hb.decide names "boss"
        self.boss = BossBrain(memory.db) if memory is not None else None
        # Living World P0 (research.py, 12-12): Lua's outcome / world-event / player-act / notice / dice lines filed
        # into the research tables (logging only: nothing here decides anything)
        self.research = Research.open(memory.db) if memory is not None else None
        # Living World S2 (social_life.py, 12-14): the NPC to NPC social hour from Lua's presences, meetings and couples
        # from causes. Lua sends its `social` lines only with the mod's npcSocialLife on, and drops its own social coins
        # only while our hb.decide names "social"
        self.social_life = SocialLife(memory.db) if memory is not None else None
        if self.social_life is not None:
            bridge.decides = list(bridge.decides) + ["social"]
        if self.boss is not None:
            bridge.decides = list(bridge.decides) + ["boss"]
        # crow squads (crows.py, mod API 1.9): the squad tactician; per-player tactical profiles live in the same
        # file. Lua only asks once our hb.decide names "crow" (its own fallback rules run otherwise)
        self.crows = CrowBrain(memory.db) if memory is not None else None
        if self.crows is not None:
            # "bandit": a 09.1 mod asks under that name (ALIAS: remove after Zombita 1.9.15)
            bridge.decides = list(bridge.decides) + ["crow", "bandit"]
        # NPCs learn each player (knowyou.py, lane KNOWYOU 12-12): the long copy of what NPCs and groups observed of
        # each player (ky lines). The Crow tactician reads the band's book too (night and road habits). Lua decides
        # alone; nothing here answers Lua
        self.knows = KnowYou(memory.db) if memory is not None else None
        if self.crows is not None:
            self.crows.knows = self.knows
        # red alert placement (colony S3, danger.DefensePlanner): a base's defenders by threat side. Pure, so it runs
        # even without the memory store. Lua only asks once our hb.decide names "defense"
        self.defense = DefensePlanner()
        bridge.decides = list(bridge.decides) + ["defense"]
        # NPCs fighting zombies together (lane C, danger.SquadPlanner): who covers whom, hold or fall back. Pure; Lua
        # only asks once our hb.decide names "squad" and keeps its own group rules otherwise
        self.squad = SquadPlanner()
        bridge.decides = list(bridge.decides) + ["squad"]
        # a group of survivors / hostiles meets a boss (lane PULSEBOSS, boss_stand.py): who stands, who helps, who
        # runs, from the whole person and the moment. Pure; Lua asks once our hb.decide names "bossStand"
        self.boss_stand = BossStandBrain()
        bridge.decides = list(bridge.decides) + ["bossStand"]
        # settlement work (colony S2, colony.ColonyPlanner): who takes which job on a settlement's board. Pure too.
        # Lua only asks once our hb.decide names "colony"; it keeps its own standby rule otherwise
        self.colony = ColonyPlanner()
        bridge.decides = list(bridge.decides) + ["colony"]
        # crews and circles (L11, crews.CrewPlanner): which crew an NPC starts and whether it joins one. Pure; Lua
        # only asks once our hb.decide names "crew" and decides by its own rule otherwise (or after a few seconds)
        self.crews = CrewPlanner()
        bridge.decides = list(bridge.decides) + ["crew"]
        # grief's way (L4, grief.GriefBrain): numb, angry, low or busy when a friend dies. Lua chose already by type;
        # it asks (event "grief") only once our hb.decide names "grief" and takes the answer within a game hour or two
        self.grief = GriefBrain(self.rng, memory)
        bridge.decides = list(bridge.decides) + ["grief"]
        # gatherings with goals (L9, gatherings.GatherPlanner): who an NPC host asks and what it hopes for. Pure; Lua
        # asks only once our hb.decide names "gather" and keeps its own guests after a few seconds without us
        self.gatherings = GatherPlanner()
        bridge.decides = list(bridge.decides) + ["gather"]
        # Pulse priors (priors.py): real players' choices weigh ours. The engine loads them (setting pulse_priors);
        # a Brain built without them (tests, the selftest) has none, so its choices don't depend on the model files
        if priors is None or self.mind is None:
            priors = Priors({}, False)
        self.priors = priors
        if self.danger is not None:
            self.danger.priors = priors
        # the learning loop (learning.py, lane LEARN 12-12): every danger moment teaches the NPC a little (its own
        # table of tactic values by situation, from the Pulse priors); the danger plan gets its learned tilt. Setting
        # npc_learning (engine.py) and Lua's live flag npcLearning (event "learnFlag")
        self.learning = Learning(memory.db, priors=priors) if self.mind is not None else None
        if self.mind is not None:
            self.mind.priors = priors          # the loot model: which building has what it wants
        # the Zombita social feed (our server only; None everywhere else): word about players reaches the NPCs
        self.social = SocialFeed.open(getattr(bridge, "lua_dir", None), memory.db)             if self.mind is not None else None
        # the Claude modes (ai.py), attached by __main__ only when one is switched on: both off = never touched
        self.claude = None
        self.jobs = None
        self.diary = None
        self.live = False
        self.judging = {}     # npc -> a close call waiting for Haiku: {ask, opts, best, deadline, key}
        self.judged = {}      # (npc, option names, game day) -> pick: the same situation the same day = the same answer
        self.big_asked = set()
        self.snaps = {}       # npc -> (rec, ctx, gt) from the latest snapshot
        self.sent = {}        # npc -> intent we sent last
        self.planned_at = {}  # npc -> game time of our last decision
        # npc -> {intent name: {"name", "until", "n", "why", "facts"}}: what Lua just refused for that NPC (a HIDE
        # with no danger in its own senses, an infeasible step) isn't offered again for a while; the next best option
        # goes instead. The same refusal again with the same facts doubles the wait (REFUSED_S .. REFUSED_MAX_S); a
        # fact that changes (a new scare, food in hand, a home) or the intent running after all starts it over
        self.refused = {}
        self.sent_log = {}    # npc -> {seq: (intent name, its next steps' names, gt, facts)} sent this boot
        self.live_danger = {}  # npc -> gt of its last danger line that saw a zombie (or a fight); gone at dangerEnd
        self.last_done = {}   # npc -> (intent name, p) it last finished (Pulse's "what players do next")
        self.asks = {}        # npc -> the question number Lua is waiting on (answered once, then dropped)
        self.dirty = set()    # npcs with an open question
        self.forgot_at = None
        self.out = {"intent": 0, "fact": 0, "rel": 0, "reply": 0, "life": 0, "say": 0}
        self.errors = 0       # handler errors caught (Brain.guarded): logged, never the end of the engine
        self.error_seen = {}  # (where, error) -> how often

    def rand(self, n):
        return self.rng.randrange(n)

    # ------------------------------------------------------------------ sending (never let one bad line stop the loop)
    def _try(self, what, fn, *a, **kw):
        try:
            r = fn(*a, **kw)
            self.out[what] = self.out.get(what, 0) + 1
            if what == "intent" and isinstance(r, dict):
                self.note_sent(r)
            return r
        except ValueError as e:
            log.warning("not sent (%s): %s", what, e)
            return None

    def fact(self, npc, kind, text, who=None, key=None, gap_h=24):
        """A memory for Lua's ring: at most FACTS_PER_DAY per NPC per game day, each key at most once per gap_h."""
        gt = self.bridge.gt
        if self.mem is None or gt is None:
            return False
        if self.mem.facts_sent_since(npc, gt - 24 * 3600) >= FACTS_PER_DAY:
            return False
        if not self.mem.fact_due(npc, key or (kind + ":" + str(who) + ":" + text[:40]), gt, gap_h):
            return False
        return self._try("fact", self.bridge.send_fact, npc, kind[:32], text[:200], who) is not None

    # ------------------------------------------------------------------ the loop
    def guarded(self, what, fn, *a):
        """fn(*a), and an error in it is logged with its traceback and counted, never the end of the engine (sweep
        11-20 #16: one bad line or handler bug stopped it for good, and a restart re-read the same line). The same
        error is logged in full the first time and then once every ERROR_LOG_EVERY times."""
        try:
            return fn(*a)
        except Exception as e:
            self.errors += 1
            # what the failed handler half wrote is undone: left open, the next commit anywhere would have saved
            # it (a lifeEnded that renamed a person's evidence but not their promises; engine audit 11-27)
            db = getattr(self.mem, "db", None)
            if db is not None:
                try:
                    if db.in_transaction:
                        db.rollback()
                except Exception:
                    pass
            key = (what, type(e).__name__, str(e)[:120])
            n = self.error_seen.get(key, 0) + 1
            self.error_seen[key] = n
            if n == 1 or n % ERROR_LOG_EVERY == 0:
                log.exception("%s failed (%d time%s); the engine goes on", what, n, "" if n == 1 else "s")
            if len(self.error_seen) > 200:
                self.error_seen.clear()
            return None

    def step(self):
        """One loop turn. Returns the intents sent."""
        for msg in self.bridge.poll():
            self.guarded("handling a %s line" % msg.get("type"), self.handle, msg)
        return self.guarded("the thinking pass", self.think) or []

    def handle(self, msg):
        """One line from Lua (a snapshot, a result, an event, talk, danger, a life that ended)."""
        t = msg["type"]
        npc = msg.get("npc") or (msg.get("rec") or {}).get("id")
        if t == "snap":
            rec = self.merge_snapshot(npc, msg)
            if rec is None:
                return                    # only changes and no full one to apply them to: asked for one
            self.snaps[npc] = (rec, msg["ctx"], msg["gt"])
            if msg.get("ask") is not None:
                self.asks[npc] = msg["ask"]
                self.dirty.add(npc)
            if self.mem is not None:
                self.mem.note_snapshot(rec, msg["ctx"], msg["gt"])
            if self.mind is not None:
                self.mind.on_snapshot(npc, rec, msg["ctx"], msg["gt"])
            if self.learning is not None and npc in self.learning.to_tell:
                # a cast member back from the dead tells its close friends what happened (learning loop)
                self.guarded("a comeback's story", self.learning.on_snapshot, npc, rec, msg["gt"], self.snaps)
        elif t == "result":
            mine = self.sent.get(npc)
            if self.mind is not None and mine is not None and msg.get("seq") == mine["seq"]:
                self.mind.on_result(npc, msg, mine.get("p"), msg["gt"])
            if msg.get("status") == "done" and protocol.is_str(msg.get("name"), protocol.MAX_KIND):
                # what it last finished (whoever chose it): what players do next after that leans the next choice
                same = mine is not None and msg.get("seq") == mine["seq"]
                self.last_done[npc] = (msg["name"], mine.get("p") if same else None)
            if mine is not None and msg.get("src") == "python" and msg.get("seq") == mine["seq"] \
                    and msg["status"] != "started":
                del self.sent[npc]        # Lua asks again when it needs the next decision
            if msg.get("src") == "python" and protocol.is_str(msg.get("name"), protocol.MAX_KIND):
                self.on_python_result(npc, msg)
        elif t == "event":
            if msg.get("who") is not None and not protocol.is_str(msg["who"], protocol.MAX_ID):
                # a person is a short string (protocol.check_from_lua doesn't check it): a number id as text, anything
                # else dropped, so the memory insert and the opinions never see a table (engine audit 11-27)
                msg = dict(msg, who=str(msg["who"])[:protocol.MAX_ID] if protocol.is_num(msg["who"]) else None)
            if self.learning is not None and Learning.wants(msg):
                self.learning.on_flag(msg)       # Lua's live flag npcLearning: no memory row
                return
            if Research.wants(msg):
                # a research line (ZNS_Outcome, Living World P0): the research tables only, never a memory
                if self.research is not None:
                    self.guarded("a research line", self.research.on_line, msg)
                return
            if msg.get("kind") == "renamed" and protocol.is_str(msg.get("text"), protocol.MAX_ID):
                self.renamed(npc, msg["text"])
            if msg.get("kind") == "left":
                self.gone(npc)
                if self.social_life is not None:
                    self.guarded("forgetting a social life", self.social_life.forget, npc)
            if msg.get("kind") == "community" and self.community is not None and \
                    str(msg.get("text") or "").startswith("ask:"):
                ans = self.community.answer(npc, msg["text"], msg.get("who"), self.snaps, msg["gt"])
                if ans is not None:
                    self._try("call", self.bridge.send_call, npc, "community", ans)
            if msg.get("kind") == "loyalty" and self.loyal is not None:
                for target, ans in self.loyal.on_event(npc, msg.get("who"), msg.get("text"), self.snaps, msg["gt"]):
                    self._try("call", self.bridge.send_call, target, "loyalty", ans)
            if msg.get("kind") == "grief" and self.grief is not None:
                ans = self.guarded("grief's way", self.grief.on_ask, npc, msg.get("who"), msg.get("text"), self.snaps)
                if ans is not None:
                    self._try("call", self.bridge.send_call, npc, "grief", ans)
            if msg.get("kind") not in ("community", "loyalty", "grief"):   # bookkeeping asks: no memory row
                self.on_event(msg)
            if M.own_death(msg.get("kind"), msg.get("text")):
                if self.learning is not None:
                    snap = self.snaps.get(npc)
                    self.send_learned(self.guarded("learning from a death", self.learning.on_death, npc,
                                                   snap[0] if snap else None, msg["gt"], self.snaps,
                                                   snap[1] if snap else None, msg.get("text")))
                self.snaps.pop(npc, None)
                self.sent.pop(npc, None)
                if self.mem is not None:
                    self.mem.unpair(npc)
        elif t == "chat":
            self.on_chat(msg)
        elif t == "danger":
            # Lua's reflexes see a zombie now: a HIDE it refused for "no danger" may be the answer again. Only a line
            # that sees one: Lua keeps sending danger lines with z = 0 for the rest of the scare, and clearing on
            # those had the engine re-offer the refused HIDE seconds later (11-24: HIDE, no, cleared, HIDE, no...)
            if self.note_danger(npc, msg.get("d"), msg["gt"]):
                self.facts_changed(npc, "HIDE", "danger in its own senses")
            if self.danger is None:
                return
            snap = self.snaps.get(npc)
            plan = self.danger.on_danger(npc, msg["d"], snap[0] if snap else None, msg["gt"])
            if self.learning is not None:
                # the moment is gathered for the learning loop; the plan comes back with its learned tilt (when on)
                plan = self.guarded("the learned tilt", self.learning.on_danger, npc, msg["d"],
                                    snap[0] if snap else None, plan, msg["gt"], snap[1] if snap else None) or plan
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "danger", plan)
        elif t == "dangerEnd":
            self.live_danger.pop(npc, None)
            if self.danger is not None:
                self.danger.on_end(npc, msg, msg["gt"])
            if self.learning is not None:
                snap = self.snaps.get(npc)
                self.send_learned(self.guarded("learning from a danger moment", self.learning.on_end, npc, msg,
                                               snap[0] if snap else None, msg["gt"], self.snaps,
                                               snap[1] if snap else None))
        elif t == "boss":
            if self.boss is not None:
                self.boss.on_snap(npc, msg)        # planned in think(): only the newest snapshot of each boss
        elif t == "bossEnd":
            if self.boss is not None:
                self.boss.on_end(npc, msg, msg["gt"])
        elif t in ("crow", "bandit"):
            if self.crows is not None:
                self.crows.on_snap(npc, msg)     # planned in think(): only the newest snapshot of each squad
        elif t in ("crowEnd", "banditEnd"):
            if self.crows is not None:
                self.guarded("a crow wave's end", self.crows.on_end, npc, msg, msg["gt"])
        elif t == "crew":
            plan = self.guarded("crew choice", self.crews.on_crew, npc, msg)
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "crew", plan)
        elif t == "gather":
            plan = self.guarded("gathering guests", self.gatherings.on_gather, npc, msg)
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "gather", plan)
        elif t == "colony":
            plan = self.guarded("settlement work picks", self.colony.on_colony, npc, msg)
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "colony", plan)
        elif t == "bossStand":
            ans = self.guarded("a stand against a boss", self.boss_stand.on_stand, npc, msg)
            if ans is not None:
                self._try("call", self.bridge.send_call, npc, "bossStand", ans)
        elif t == "squad":
            plan = self.guarded("squad tactics", self.squad.on_squad, npc, msg)
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "squad", plan)
        elif t == "defense":
            plan = self.guarded("red alert placement", self.defense.on_defense, npc, msg)
            if plan is not None:
                self._try("call", self.bridge.send_call, npc, "defense", plan)
        elif t == "social":
            sl = self.social_life
            if sl is not None:
                if sl.life is None:
                    # the server's world (save) id seeds each pair's chemistry, so couples differ between servers
                    lw = getattr(self.bridge, "lua_world", None)       # a property: Lua's head names the world
                    sl.world = (lw if protocol.is_str(lw, protocol.MAX_ID) else None) or \
                        (self.mem.world() if self.mem is not None else None) or "0"
                    # an arrangement due ("see you here in two days") is one of the mind's options (L5's source
                    # hook); registered only once the game runs the social hour (the switch on)
                    mind_mod.add_source("town_life", sl.options)
                self.guarded("a social line", sl.on_line, msg)
        elif t == "ky":
            # what an NPC or group observed of a player (KNOWYOU): the long copy only, no answer (gt = game seconds)
            if self.knows is not None:
                self.guarded("what NPCs know of a player", self.knows.on_line, msg, msg["gt"] / 3600.0)
        elif t == "lifeEnded":
            if getattr(self, "knows", None) is not None:
                self.guarded("forgetting a dead character's books", self.knows.forget, msg["who"])
            if self.mind is not None:
                old = self.mind.forget_person(msg["who"], msg["gt"])
                log.info("%s's character died: the next one is a stranger (the past kept as %s)", msg["who"], old)

    def think(self):
        """After the lines: heartbeat, the slower passes, and a decision for every NPC with an open question. Each
        part and each NPC is guarded on its own: one failing never stops the others."""
        if self.chat is not None:
            self.bridge.chat_ready = self.chat.available()
        else:
            self.bridge.chat_ready = False
        self.bridge.tick()
        if not self.bridge.lua_alive():
            return []
        if self.social is not None:
            self.social_tick()
        gt = self.bridge.gt
        if self.boss is not None and (self.boss.waiting or self.boss.fights):
            # first: a boss plan is wanted within the mod's wait (its own Lua rules run without one)
            for npc, plan in self.guarded("boss tactics", self.boss.tick, gt) or []:
                self._try("call", self.bridge.send_call, npc, "boss", plan)
        if self.crows is not None and (self.crows.waiting or self.crows.squads):
            # a squad plan is wanted within its snapshot gap too (Lua's fallback runs without one)
            for npc, plan in self.guarded("crow squads", self.crows.tick, gt) or []:
                self._try("call", self.bridge.send_call, npc, self.crows.fn_of(npc), plan)
        if self.chat is not None:
            for rep in self.chat.poll():
                self.guarded("a typed-talk reply", self.send_reply, rep)
        self.guarded("judging close calls", self.finish_judging, gt)
        if self.jobs is not None and self.big_asked:
            self.guarded("big choices", self.finish_big, gt)
        if self.diary is not None:
            self.guarded("the living diary", self.diary.tick, gt)
        if self.world is not None:
            for target, fn, args in self.guarded("the world catch-up", self.world.tick) or []:
                self._try("call", self.bridge.send_call, target, fn, args)
        if self.social_life is not None and self.social_life.busy:
            # the social hour (Living World S2): at most turn_budget.SOCIAL_MS a turn, the rest next turn
            self.guarded("the social hour", self.social_hour, gt)
        if self.mem is not None and (self.forgot_at is None or gt - self.forgot_at >= FORGET_EVERY_S):
            self.forgot_at = gt
            gone = self.guarded("forgetting", self.mem.forget, gt)
            if self.mind is not None:
                gone = (gone or 0) + (self.guarded("forgetting (the mind)", self.mind.forget, gt) or 0)
            if gone:
                log.info("forgot %d faded memories", gone)
        out = []
        # the per-turn time budget (Living World S1, turn_budget.py): NPCs in danger or with a need about to turn
        # serious first; past the budget the rest stay asked and are decided next turn (Lua waits 4 s for us)
        dirty, self.dirty = [n for n in self.dirty if n in self.snaps], set()
        budget = turn_budget.TurnBudget(getattr(self, "budget_ms", turn_budget.BUDGET_MS))
        done, left = turn_budget.split(dirty, self.urgent_npc, lambda npc: self.guarded(
            "deciding for %s" % npc, self.decide, npc, self.asks.pop(npc, None)), budget)
        self.dirty.update(left)
        for _, it in done:
            if it is not None:
                out.append(it)
        return out

    def social_hour(self, gt):
        calls, facts = self.social_life.tick(gt)
        for npc, args in calls:
            self._try("call", self.bridge.send_call, npc, "social", args)
        for npc, kind, text, who in facts:
            self.fact(npc, kind, text, who, key="social:" + str(who) + ":" + text[:24], gap_h=24)

    def urgent_npc(self, npc):
        """For the turn budget: in live danger now, or urgent by its snapshot (Brain.urgent)."""
        if npc in self.live_danger:
            return True
        snap = self.snaps.get(npc)
        return bool(snap and self.urgent(snap[0], snap[1]))

    # ------------------------------------------------------------------ layer 5 + 6: events
    def on_event(self, msg):
        if self.mem is None:
            return
        npc, kind, who, text, gt = msg["npc"], msg["kind"], msg.get("who"), msg.get("text"), msg["gt"]
        if kind in ("traffic", "roads", "catchup"):
            # the world (11-28): a far car asking its way, roads Lua drove, a catch-up slice. Not a memory
            if self.world is not None:
                for target, fn, args in self.world.on_event(kind, text, self.snaps, gt):
                    self._try("call", self.bridge.send_call, target, fn, args)
            return
        if kind == "looted":
            # loot knowledge (11-27): a building an NPC emptied, for every NPC's LOOT choice (offscreen.py's world
            # table). A fact about the world, not a memory: no event row, no opinions
            if self.off is not None:
                self.off.on_event(npc, kind, text, None, gt)
            return
        if self.social is not None:
            self.social.saw_name(who)
        back = None
        if M.is_person(who):
            p = self.mem.person(npc, who)
            if p["last_gt"] is not None and gt - p["last_gt"] >= RETURN_H * 3600:
                back = p
        self.mem.add_event(npc, gt, kind, who, text)
        rels, facts = relations.on_event(self.mem, npc, gt, kind, who, text)
        if self.mind is not None:
            snap = self.snaps.get(npc)
            self.mind.on_event(npc, msg, snap[0] if snap else None)
            if kind in ("offLoot", "offHurt"):
                self.off.on_event(npc, kind, text, snap[0] if snap else None, gt)
            for w, field, delta, why in rels:
                self.mind.on_rel(npc, w, field, delta, why, gt)
        for w, field, delta, why in rels:
            log.info("%s rel %s %s %+d (%s)", npc, w, field, delta, why)
            self._try("rel", self.bridge.send_rel, npc, w, field, delta)
        for f in facts:
            self.fact(npc, f["kind"], f["text"], f.get("who"), key=f["kind"] + ":" + str(f.get("who")), gap_h=72)
        if back is not None:
            notes = self.mem.notes(npc, who, limit=1)
            if notes:
                text = "%s came back. Last time they told me: %s" % (who, notes[0]["text"])
            else:
                text = "%s came back after a while" % who
            self.fact(npc, "back", text, who, key="back:" + who, gap_h=RETURN_H)

    # ------------------------------------------------------------------ layer 6: free talk
    def social_tick(self):
        """Every 30 s: new feed lines, what people say about the players each NPC knows, rumour seeds."""
        try:
            if self.social.poll() is None:
                return
            gt = self.bridge.gt or 0
            day = day_of(gt)
            for npc, (rec, _, _) in list(self.snaps.items()):
                if rec.get("alive") is False:
                    continue
                for who in list((rec.get("rel") or {}).keys()):
                    if is_player_name(who) and who not in self.snaps:
                        self.social.heard(self.mind, npc, rec, who, day, gt)
            for npc, who, kind, c in self.social.seeds(self.snaps):
                self._try("call", self.bridge.send_call, npc, "rumor", {"who": who, "k": kind, "c": c})
        except Exception as e:                       # the feed is a nice-to-have: never stops the thinking
            log.warning("social feed skipped this time: %s", type(e).__name__)

    def on_chat(self, msg):
        npc, gt = msg["npc"], msg["gt"]
        if self.mem is not None:
            self.mem.add_event(npc, gt, "chat", msg.get("who"), None, imp=0.15)
        if self.lang is not None and (self.chat is None or not self.chat.available()):
            return self.answer_typed(msg)
        if self.chat is None or self.mem is None:
            rep = {"npc": npc, "who": msg["who"], "id": msg["id"], "fallback": True, "tone": "neutral", "source": "off"}
            return self.send_reply(rep)
        snap = self.snaps.get(npc)
        if snap is not None:
            rec, ctx = snap[0], snap[1]
        else:
            known = self.mem.npc(npc)
            rec, ctx = (known["rec"], known["ctx"]) if known else (None, None)
        if msg.get("rec") is not None:
            # the chat line's record is the freshest; it carries only this player's relationship, keep the others
            fresh = dict(msg["rec"])
            fresh["rel"] = dict((rec or {}).get("rel") or {}, **(fresh.get("rel") or {}))
            rec = fresh
            ctx = dict(ctx or {}, **(msg.get("ctx") or {}))
        rep = self.chat.on_chat(msg, rec, ctx, gt)
        if rep is not None:
            self.send_reply(rep)

    # ------------------------------------------------------------------ live mode (ai.py): close calls, big choices
    def attach_ai(self, claude, jobs, settings, diary=None):
        self.claude, self.jobs, self.diary = claude, jobs, diary
        self.live = bool(settings.get("live"))
        self.ai_settings = settings

    def live_on(self):
        return self.live and self.claude is not None and self.claude.available()

    def start_judging(self, npc, rec, ctx, gt, ask, best, opts):
        """A close call (top two within 10%): Haiku weighs the top 3 while Lua waits (at most 2.5 s real), else the
        engine's own pick goes. The same situation the same game day gets the same answer, without a call."""
        names = tuple(o.name + str(o.offer or "") for o in opts[:3])
        ck = (npc, names, int(gt // 86400))
        if len(self.judged) > JUDGED_KEEP:
            # only today's answers are ever used again
            self.judged = {k: v for k, v in self.judged.items() if k[2] >= ck[2]}
        if ck in self.judged:
            pick, reason = self.judged[ck]
            return self.send_choice(npc, rec, ask, opts[pick] if pick < len(opts) else best, reason)
        from . import ai
        key = ("judge", npc, ask)
        prompt = ai.judge_prompt(rec.get("name") or npc, rec, ctx, opts)
        if not self.jobs.submit(key, self.claude.ask, "judge", self.ai_settings["live_model"], prompt,
                                ai.JUDGE_SCHEMA, "low", 2.5, 1024):
            return self.send_choice(npc, rec, ask, best, None)
        self.judging[npc] = {"ask": ask, "opts": opts, "best": best, "rec": rec, "key": key, "ck": ck,
                             "deadline": self.bridge.clock() + 2.5}
        return None

    def finish_judging(self, gt):
        now = self.bridge.clock()
        for npc in list(self.judging):
            j = self.judging[npc]
            if self.jobs.done(j["key"]):
                del self.judging[npc]
                res = self.jobs.take(j["key"])
                pick = res.get("pick") if isinstance(res, dict) else None
                if isinstance(pick, int) and 0 <= pick < min(3, len(j["opts"])):
                    reason = res.get("reason")
                    self.judged[j["ck"]] = (pick, reason)
                    self.send_choice(npc, j["rec"], j["ask"], j["opts"][pick], reason)
                else:
                    self.send_choice(npc, j["rec"], j["ask"], j["best"], None)
            elif now >= j["deadline"]:
                del self.judging[npc]
                drop = getattr(self.jobs, "drop", None)
                if drop is not None:
                    drop(j["key"])
                self.send_choice(npc, j["rec"], j["ask"], j["best"], None)     # too slow: our own pick

    def send_choice(self, npc, rec, ask, best, own_words=None, alts=()):
        """Send the chosen option as the answer to question `ask`. When the bridge won't take it (a param the
        installed mod checks differently, an intent it doesn't know), the next best of `alts` goes instead: before
        11-27 the question went unanswered and Lua waited its 4 s for nothing (engine audit 11-27)."""
        for i, o in enumerate([best] + [a for a in alts if a is not best][:SEND_ALTS]):
            sent = self._send_option(npc, rec, ask, o, own_words if i == 0 else None)
            if sent is None and self.bridge.gt is None:
                return None                    # nothing goes before Lua has told us the time
            if sent is not None:
                if i:
                    log.info("%s: sent %s instead (the bridge took no %s)", npc, o.name, best.name)
                return sent
        return None

    def _send_option(self, npc, rec, ask, best, own_words=None):
        why = None
        if own_words:
            from .ai import short
            why = {"k": "own", "v": {"thing": short(own_words)}}
        elif best.why is not None:
            key, v = best.why
            why = {"k": key}
            if v:
                why["v"] = {k: (x if isinstance(x, (int, float)) else str(x)[:protocol.MAX_ID]) for k, x in v.items()}
        if best.offer is not None:
            sent = self._try("intent", self.bridge.send_intent, npc, best.name, None, self.ttl, rec.get("rev"), ask,
                             offer=best.offer, why=why)
        else:
            sent = self._try("intent", self.bridge.send_intent, npc, best.name, best.p, self.ttl, rec.get("rev"), ask,
                             next_steps=best.next, why=why)
        if sent is not None:
            self.sent[npc] = sent
        return sent

    def send_learned(self, out):
        """The learning loop's words: `learn` calls (lessons, win rate) and the top lesson as a memory fact."""
        for npc, what, args in out or []:
            if what == "call":
                self._try("call", self.bridge.send_call, npc, "learn", args)
            elif what == "fact":
                kind, text, key = args
                self.fact(npc, kind, text, key=key, gap_h=72)
            elif what == "say":
                self._try("say", self.bridge.send_say, npc, args[:200], 120)

    def gone(self, npc):
        """It moved away from the region (F1 population): its record is removed right after, so it's no longer one
        to think for, visit, help or write a diary for. Its past stays in memory."""
        for d in (self.snaps, self.sent, self.asks, self.judging, self.last_done, self.refused, self.sent_log,
                  self.live_danger, self.planned_at):
            d.pop(npc, None)
        if getattr(self, "learning", None) is not None:
            self.learning.forget(npc)
        self.dirty.discard(npc)
        if self.mem is not None:
            self.mem.db.execute("UPDATE npcs SET alive = 0 WHERE npc = ?", (npc,))
            self.mem.db.commit()

    def renamed(self, npc, name):
        """An admin renamed this NPC (ZNS_NamesServer, G4): the new name everywhere at once (the next snapshot would
        bring it too). Names are any short text now ("xX_Ninja_Xx"), never assumed to be "First Last"."""
        snap = self.snaps.get(npc)
        if snap is not None:
            rec = dict(snap[0], name=name)
            self.snaps[npc] = (rec, snap[1], snap[2])
        if self.mem is not None:
            self.mem.db.execute("UPDATE npcs SET name=? WHERE npc=?", (name, npc))
            self.mem.db.commit()

    def answer_typed(self, msg):
        """Typed talk without a model: the language layer understands it (or hands it to Lua's matcher)."""
        npc, who, gt = msg["npc"], msg["who"], msg["gt"]
        snap = self.snaps.get(npc)
        rec = (msg.get("rec") or (snap[0] if snap else None)) or {}
        ctx = dict((snap[1] if snap else {}) or {}, **(msg.get("ctx") or {}))
        a = self.lang.answer(npc, who, msg.get("text") or "", rec, ctx, gt)
        if a["tone"] != "neutral":
            for w, field, delta, why in relations.on_chat_tone(self.mem, npc, gt, who, a["tone"]) or []:
                self._try("rel", self.bridge.send_rel, npc, w, field, delta)
        rep = {"npc": npc, "who": who, "id": msg["id"], "tone": a["tone"], "source": "lang:" + a["intent"],
               "key": a.get("key"), "vars": a.get("vars"), "fallback": a.get("fallback", False)}
        return self.send_reply(rep)

    def send_reply(self, rep):
        if self.lang is not None and rep.get("source") not in (None, "model") and rep.get("text") is not None \
                and not str(rep.get("source")).startswith("lang:"):
            # the model didn't answer (slow, off, over the cap, busy, the guard): never a canned line from code,
            # the typed-talk matcher answers from Nin's lines
            rep = dict(rep, text=None, fallback=True)
        text = rep.get("text")
        log.info("%s -> %s [%s] %s", rep["npc"], rep["who"], rep["source"],
                 text if text is not None else (rep.get("key") or "matcher"))
        self._try("reply", self.bridge.send_reply, rep["npc"], rep["who"], rep["id"],
                  text[:200] if text is not None else None, rep.get("tone"), key=rep.get("key"),
                  vars=rep.get("vars"), fallback=rep.get("fallback", False))
        if rep.get("note"):
            self.fact(rep["npc"], "heard", "%s told me: %s" % (rep["who"], rep["note"]), rep["who"],
                      key="heard:" + rep["who"] + ":" + rep["note"][:40], gap_h=24 * 30)

    # ------------------------------------------------------------------ layer 4 + 7: decisions
    def decide(self, npc, ask=None):
        """Answer Lua's question `ask` for this NPC: one intent, sent once, carrying the question's number. A
        re-think (ctx.rethink: asked while busy) is answered "keep" unless something urgent isn't being handled."""
        rec, ctx, _ = self.snaps[npc]
        if rec.get("alive") is False:
            return None
        cur = rec.get("intent")
        if cur is not None and intents.prio(cur) >= REFLEX_PRIO:
            return None
        gt = self.bridge.gt
        self.planned_at[npc] = gt
        if ctx.get("far") and isinstance(ctx.get("off"), dict) and self.off is not None:
            # F3: a far NPC with no body, carried out off-screen (only what ctx.off.can lists works there)
            best, opts = self.off.choose(npc, rec, ctx, gt, self.snaps, self.rand)
            best, opts = self.not_refused(npc, best, opts)
            if best is not None and self.priors.on:
                # real players' routine leans off-screen life too (before 11-27 only NPCs near a player got it; most
                # NPCs are far): its hour, at home or out, calm (pressure is offscreen.py's business)
                off = ctx["off"]
                octx = {"hour": off.get("hod"), "danger": 0, "weather": ctx.get("weather"),
                        "atHome": not (off.get("out") or off.get("travelling")) and rec.get("home") is not None}
                if not protocol.is_num(octx["hour"]) or not 0 <= octx["hour"] < 24:
                    octx.pop("hour")
                self.priors.weigh_options(npc, rec, octx, opts, self.last_done.get(npc))
                best = opts[0]
            return self.send_choice(npc, rec, ask, best, alts=opts) if best is not None else None
        if ctx.get("rethink") and cur is not None:
            if not self.urgent(rec, ctx) or self.handles(cur, rec, ctx):
                return self._try("intent", self.bridge.send_intent, npc, cur.get("name") or "IDLE", None,
                                 self.ttl, rec.get("rev"), ask, keep=True)
            if self.mind is not None:
                # something urgent it isn't handling: the mind's choice (its places, what Lua refused, a HIDE Lua
                # would refuse left out, the Pulse lean, a reason), not the bare planner port (engine audit 11-27)
                best, opts = self.choose_mind(npc, rec, ctx, gt)
                if best is None or (best.offer is None and best.name == cur.get("name")):
                    return self._try("intent", self.bridge.send_intent, npc, cur.get("name") or "IDLE", None,
                                     self.ttl, rec.get("rev"), ask, keep=True)
                return self.send_choice(npc, rec, ask, best, alts=opts)
            _, _, it = planner.choose(rec, ctx, gt, self.rand)
            if it["name"] == cur.get("name"):
                return self._try("intent", self.bridge.send_intent, npc, it["name"], None, self.ttl,
                                 rec.get("rev"), ask, keep=True)
            sent = self._try("intent", self.bridge.send_intent, npc, it["name"], it["p"], self.ttl, rec.get("rev"),
                             ask, next_steps=self.next_steps(rec, ctx, it))
            if sent is not None:
                self.sent[npc] = sent
            return sent
        if self.life_on and cur is None:
            it = self.life_choice(npc, rec, ctx, gt, ask)
            if it is not None:
                return it
        if self.mind is not None:
            return self.decide_mind(npc, rec, ctx, gt, ask)
        _, _, it = planner.choose(rec, ctx, gt, self.rand)
        offer = self.pick_offer(rec, ctx)
        if offer is not None:
            sent = self._try("intent", self.bridge.send_intent, npc, offer["name"], None, self.ttl, rec.get("rev"),
                             ask, offer=offer["k"])
        else:
            sent = self._try("intent", self.bridge.send_intent, npc, it["name"], it["p"], self.ttl, rec.get("rev"),
                             ask, next_steps=self.next_steps(rec, ctx, it))
        if sent is not None:
            self.sent[npc] = sent
        return sent

    def not_refused(self, npc, best, opts):
        """The best option Lua hasn't just refused for this NPC (Brain.refused), and the options left."""
        r = self.refused.get(npc)
        if not r or best is None:
            return best, opts
        now = self.bridge.clock()
        snap = self.snaps.get(npc)
        for name in list(r):
            e = r[name]
            why = self.changed(e, snap[0], snap[1]) if snap is not None else None
            if why is not None:
                self.facts_changed(npc, name, why)
            elif now - e["until"] > REFUSED_MAX_S:
                del r[name]                   # long past and not refused again since: a fresh start next time
        r = self.refused.get(npc)
        if not r:
            self.refused.pop(npc, None)
            return best, opts
        blocked = {name for name, e in r.items() if now < e["until"]}
        if not blocked:
            return best, opts
        left = [o for o in opts if o.name not in blocked]
        return (left[0] if left else None), left

    # ------------------------------------------------------------------ what Lua refused, and why
    def facts_of(self, npc):
        """What a refusal can hinge on, from the latest snapshot: the danger it saw, its record revision, a home,
        food and water on it (ZNS_Bridge B.feasible's reasons)."""
        snap = self.snaps.get(npc)
        rec, ctx = (snap[0], snap[1]) if snap is not None else ({}, {})
        sup = rec.get("supplies") or {}
        d = ctx.get("danger")
        return {"danger": d if isinstance(d, (int, float)) else 0, "rev": rec.get("rev"),
                "home": rec.get("home") is not None, "food": (sup.get("food") or 0) > 0,
                "water": (sup.get("water") or 0) > 0}

    def changed(self, e, rec, ctx):
        """What changed since Lua said no (a short reason), or None: then Lua would say no again."""
        f = e["facts"]
        d = ctx.get("danger")
        d = d if isinstance(d, (int, float)) else 0
        if d > f["danger"] + DANGER_RISE:
            return "a new scare"
        sup = rec.get("supplies") or {}
        if (rec.get("home") is not None) != f["home"]:
            return "home"
        if ((sup.get("food") or 0) > 0) != f["food"]:
            return "food"
        if ((sup.get("water") or 0) > 0) != f["water"]:
            return "water"
        if e["name"] in REV_FACTS and rec.get("rev") != f["rev"]:
            return "what it carries"
        return None

    def facts_changed(self, npc, name, why):
        r = self.refused.get(npc)
        if r and r.pop(name, None) is not None:
            log.info("%s: %s may be offered again (%s)", npc, name, why)
            if not r:
                del self.refused[npc]

    def note_sent(self, it):
        npc, seq = it.get("npc"), it.get("seq")
        if not protocol.is_int(seq) or seq < 1:
            return
        nxt = tuple(s.get("name") for s in (it.get("next") or []) if isinstance(s, dict) and s.get("name"))
        sent = self.sent_log.setdefault(npc, {})
        sent[seq] = (it.get("name"), nxt, self.bridge.gt, self.facts_of(npc))
        while len(sent) > SENT_KEPT:
            del sent[min(sent)]

    def on_python_result(self, npc, msg):
        """A result for one of the engine's intents. Only our own count (a seq sent this boot, the same name or one of
        its next steps, not older than the send): at a restart Lua's file still holds the last engine's results, and
        their seqs start over like ours (11-16: two old HIDE refusals at every boot)."""
        sent = (self.sent_log.get(npc) or {}).get(msg.get("seq"))
        name, status = msg["name"], msg.get("status")
        if sent is None or (name != sent[0] and name not in sent[1]) or \
                (sent[2] is not None and isinstance(msg.get("gt"), (int, float)) and msg["gt"] < sent[2]):
            if status == "rejected":
                log.debug("%s: a refusal of %s (seq %s) we didn't send this boot, ignored", npc, name, msg.get("seq"))
            return
        if status in ("started", "done"):
            self.facts_changed(npc, name, "it ran")
            return
        if status != "rejected":
            return
        why = str(msg.get("why") or "")[:64]
        if protocol.late_reject(why):
            # "expired", "not the current question", "busy with HIDE"...: our answer came at the wrong moment, not a
            # no to the option. Banning it would only withhold the best choice (sweep 11-20 engine #9)
            log.debug("%s: our %s came too late or at the wrong moment (%s), not a refusal", npc, name, why)
            return
        r = self.refused.setdefault(npc, {})
        e = r.get(name)
        snap = self.snaps.get(npc)
        same = e is not None and e["why"] == why and (snap is None or self.changed(e, snap[0], snap[1]) is None)
        n = e["n"] + 1 if same else 1
        wait = REFUSED_HOLD.get(why) or min(REFUSED_S * 2 ** (n - 1), REFUSED_MAX_S)
        # the facts it decided on (the danger it saw then, not the fading one now), kept from the first of a run
        r[name] = {"name": name, "until": self.bridge.clock() + wait, "n": n, "why": why,
                   "facts": e["facts"] if same else sent[3]}
        log.info("%s refused our %s (%s): not offered again for %d s%s", npc, name, why, wait,
                 (" (the same no %d times in a row)" % n) if n > 1 else "")

    def decide_mind(self, npc, rec, ctx, gt, ask):
        """The engine's own thinking (mind.py): the best option with its trade-offs, its reason as `why`."""
        best, opts = self.choose_mind(npc, rec, ctx, gt)
        if best is None:
            return None
        log.debug("%s chose %r over %s", npc, best, opts[1:4])
        if getattr(best, "close", False):
            self.out["close"] = self.out.get("close", 0) + 1
            if ask is not None and self.live_on() and npc not in self.judging:
                return self.start_judging(npc, rec, ctx, gt, ask, best, opts)
        return self.send_choice(npc, rec, ask, best, alts=opts)

    # ------------------------------------------------------------------ live danger (what Lua's own senses see)
    def note_danger(self, npc, d, gt):
        """A `danger` line: True when its senses see a zombie (or it is fighting) right now. Lua sends one every
        ~33 game s for the whole scare, also after the zombie is gone (d.z = 0, 11-24 zns_out)."""
        d = d if isinstance(d, dict) else {}
        z = d.get("z")
        live = (protocol.is_num(z) and z > 0) or d.get("fighting") is True or \
            (isinstance(d.get("near"), list) and len(d["near"]) > 0)
        if live:
            self.live_danger[npc] = gt
        return live

    def alarm_of(self, rec, gt):
        """The fading scare Lua adds to ctx.danger (ZNS_Senses.alarm: 1 at the newest danger spot, 0 an hour on),
        from the snapshot's danger spots (h = game hours). None when it sent none."""
        hs = [s.get("h") for s in (rec.get("dangers") or []) if isinstance(s, dict) and protocol.is_num(s.get("h"))]
        if not hs or not protocol.is_num(gt):
            return None
        return max(0.0, 1 - (gt / 3600.0 - max(hs)) / ALARM_FADE_H)

    def hide_refused_now(self, npc, rec, ctx, gt):
        """Would Lua refuse an engine HIDE now? It runs one only while its own live danger is over 0.2
        (ZNS_Brain.decideEngine "no danger here now"). ctx.danger = max(live, alarm): when the fading alarm explains
        all of it and no danger line saw a zombie lately, the danger is the scare fading, and a HIDE only gets a no
        (11-24 log: 4 refusals in 11 minutes, each followed by Lua's own HIDE)."""
        live = ctx.get("live")
        if protocol.is_num(live):
            # the mod tells its live danger apart (proposal in docs/ENGINE_AUDIT_2026-11-27.md): Lua's own rule
            return live <= LUA_HIDE_LIVE
        last = self.live_danger.get(npc)
        if last is not None and protocol.is_num(gt) and gt - last <= LIVE_DANGER_S:
            return False
        d = ctx.get("danger")
        alarm = self.alarm_of(rec, gt)
        if not protocol.is_num(d) or alarm is None:
            return False                       # an older mod (no spots) or no danger number: as before
        return d <= alarm + ALARM_SLACK

    def choose_mind(self, npc, rec, ctx, gt):
        """(best, options) from the mind with what Lua would refuse left out and the Pulse priors' lean: shared by a
        fresh question and an urgent re-think."""
        if self.off is not None:
            self.off.sync_looted(npc, gt, lately=True)   # what others emptied: its places skip those (loot 11-27)
        best, opts = self.mind.choose(npc, rec, ctx, gt, self.snaps, self.rand)
        if best is not None and any(o.name == "HIDE" for o in opts) and self.hide_refused_now(npc, rec, ctx, gt):
            opts = [o for o in opts if o.name != "HIDE"]
            best = opts[0] if opts else None
            self.out["hide_skipped"] = self.out.get("hide_skipped", 0) + 1
        best, opts = self.not_refused(npc, best, opts)
        if best is None:
            return None, opts
        if self.off is not None:
            # a LOOT still aimed at a building someone emptied (Lua's ctx.loot knows only its own): elsewhere, or less
            opts = self.off.looted_filter(npc, rec, ctx, opts, gt)
            best = opts[0]
        if self.priors.on:
            self.priors.weigh_options(npc, rec, ctx, opts, self.last_done.get(npc))
            best = opts[0]
            if best.name == "LOOT" and isinstance((best.p or {}).get("x"), (int, float)):
                # what it goes for (the mind's reason, else what it is out of): the loot model picks the room
                want = getattr(best, "want", None) or self.priors.want_of(rec)
                rooms = self.mind.rooms_near(npc, best.p["x"], best.p["y"])
                room = self.priors.first_room(npc, rooms, want, rec, ctx)
                if room is not None and (room["x"], room["y"]) != (best.p["x"], best.p["y"]):
                    self.priors.note("search", "%s LOOT goes to the %s first (%d,%d)" % (npc, room["n"], room["x"],
                                                                                       room["y"]))
                    best.p = dict(best.p, x=room["x"], y=room["y"], z=room["z"])
                # what it takes there (Nin 11-16): the loot model's groups ride on the LOOT; Lua ranks by them
                take = self.priors.loot_want(rooms, want, rec, ctx)
                if take:
                    best.p = dict(best.p, want=take)
                    self.priors.note("loot", "%s LOOT takes %s" % (npc, ", ".join(
                        "%s %.2f" % kv for kv in sorted(take.items(), key=lambda kv: -kv[1]))), key=npc)
        return best, opts

    def ask_big(self, npc, rec, c, gt):
        from . import ai
        key = ("big", npc, c["choice"])
        if key in self.big_asked:
            return
        mems = [e["kind"] + (": " + e["text"][:60] if e.get("text") else "")
                for e in self.mem.events(npc, since_gt=gt - 3 * 86400, limit=12)]
        prompt = ai.big_prompt(rec.get("name") or npc, rec, c["choice"], str(c.get("detail"))[:120], mems)
        if self.jobs.submit(key, self.claude.ask, "big", self.ai_settings["big_model"], prompt, ai.BIG_SCHEMA,
                            "medium", 30.0, 4096):
            self.big_asked.add(key)

    def finish_big(self, gt):
        for key in [k for k in self.big_asked if self.jobs.done(k)]:
            self.big_asked.discard(key)
            _, npc, choice = key
            res = self.jobs.take(key)
            if isinstance(res, dict) and res.get("go") is True:
                from .ai import short
                self.mind.set_goal(npc, "big_ok:" + choice, gt, gt + 2 * 86400, short(res.get("reason")))
            elif isinstance(res, dict):
                # it thought it over and stays: the same choice waits its usual time (life.py's cooldown)
                self.mem.log_life(npc, choice, gt, "declined: " + str(res.get("reason"))[:120])

    def merge_snapshot(self, npc, msg):
        """A full snapshot as is; a changes-only one (`delta`) merged into the last full one we have. None when we
        have none (then hb.need asks Lua for a full one) or the merged record doesn't check out."""
        rec = msg["rec"]
        if not msg.get("delta"):
            self.bridge.need_full.discard(npc)
            return rec
        base = self.snaps.get(npc)
        if base is None:
            self.bridge.need_full.add(npc)
            return None
        merged = dict(base[0])
        merged.update(rec)
        ok, why = protocol.check_snapshot_rec(merged)
        if not ok:
            log.warning("%s: merged snapshot doesn't check out (%s), asking for a full one", npc, why)
            self.bridge.need_full.add(npc)
            return None
        return merged

    # ------------------------------------------------------------------ the advisers and short plans
    def urgent(self, rec, ctx):
        """Something that beats any adviser's idea: real danger, or a need about to turn serious."""
        if (ctx.get("danger") or 0) >= URGENT_DANGER:
            return True
        needs = rec.get("needs") or {}
        return any((needs.get(k) if needs.get(k) is not None else 100) < CRITICAL_NEED
                   for k in ("hunger", "thirst", "energy"))

    HANDLES = {"hunger": {"EAT", "COOK", "LOOT"}, "thirst": {"DRINK", "LOOT"}, "energy": {"SLEEP"},
               "danger": {"HIDE", "GO_HOME", "FLEE", "FIGHT", "CLEAR_ZOMBIES"}}

    def handles(self, cur, rec, ctx):
        """Is what it does now already the answer to what's urgent?"""
        name = cur.get("name")
        if (ctx.get("danger") or 0) >= URGENT_DANGER:
            return name in self.HANDLES["danger"]
        needs = rec.get("needs") or {}
        for k in ("hunger", "thirst", "energy"):
            v = needs.get(k)
            if v is not None and v < CRITICAL_NEED and name not in self.HANDLES[k]:
                return False
        return True

    def pick_offer(self, rec, ctx):
        """One of the Lua systems' ideas (ctx.offers), or None for our own choice. A resumed plan first (a visit or
        patrol cut short), then the oldest idea; never while something is urgent."""
        offers = [o for o in (ctx.get("offers") or []) if isinstance(o, dict) and protocol.is_offer(o.get("k"))]
        if not offers or self.urgent(rec, ctx):
            return None
        for o in offers:
            if o.get("resume"):
                return o
        return offers[0]

    def next_steps(self, rec, ctx, it):
        """What naturally follows our own choice (a short plan, so Lua doesn't wait between steps)."""
        needs = rec.get("needs") or {}
        hunger = needs.get("hunger") if needs.get("hunger") is not None else 100
        if it["name"] == "LOOT" and hunger < 60:
            return [{"name": "EAT", "p": {}}]          # found food: eat before heading on
        return None

    def life_choice(self, npc, rec, ctx, gt, ask=None):
        snaps = {k: v for k, v in self.snaps.items()}
        c = life.choose(self.mem, npc, rec, ctx, gt, snaps, self.rand)
        if c is None:
            return None
        if c["name"] is None:
            # a choice with nothing to do (wish_player, companions off): the memory only, then life goes on
            self.mem.log_life(npc, c["choice"], gt, str(c["detail"]))
            log.info("%s life choice %s (no intent) (%s)", npc, c["choice"], c["detail"])
            for who_npc, kind, text, who in c["facts"]:
                self.fact(who_npc, kind, text, who, key="life:" + c["choice"], gap_h=24)
            for a, b, field, delta in c["rels"]:
                self._try("rel", self.bridge.send_rel, a, b, field, delta)
            return None
        why = None
        if self.live_on() and self.mind is not None:
            # live: a big choice is weighed by Sonnet first (off the loop); until it says go, life goes on as usual
            ok = self.mind.goal(npc, "big_ok:" + c["choice"], gt)
            if ok is None:
                self.ask_big(npc, rec, c, gt)
                return None
            self.mind.drop_goal(npc, "big_ok:" + c["choice"])
            if ok.get("data"):
                why = {"k": "own", "v": {"thing": ok["data"][:protocol.MAX_ID]}}
        sent = self._try("intent", self.bridge.send_intent, npc, c["name"], c["p"], c["ttl"], rec.get("rev"), ask,
                         why=why)
        if sent is None:
            return None
        self.out["life"] += 1
        self.sent[npc] = sent
        self.mem.log_life(npc, c["choice"], gt, str(c["detail"]))
        self.mem.add_event(npc, gt, "life", None, c["choice"], imp=0.7)
        log.info("%s life choice %s -> %s %s (%s)", npc, c["choice"], c["name"], c["p"], c["detail"])
        for who_npc, kind, text, who in c["facts"]:
            self.fact(who_npc, kind, text, who, key="life:" + c["choice"], gap_h=24)
        for a, b, field, delta in c["rels"]:
            self._try("rel", self.bridge.send_rel, a, b, field, delta)
        return sent
