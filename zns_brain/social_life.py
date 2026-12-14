"""Living World S2: the S1 social model wired into the game (12-14; docs/LIVING_WORLD_V2_2026-12-09.md Part 2B and
Part 4.1 S2, docs/LANE_LWS2_2026-12-14.md).

S1 built the model and the town sim (social_graph, meetings, appraisal, town_life). Here the Brain runs it on the real
world. Lua (server/ZNS/ZNS_SocialLife.lua) sends it only with the switch npcSocialLife on and this engine saying it
decides "social" (hb.decide); otherwise nothing here runs and Lua keeps its old social coins.

In, one `social` line per slice of a game hour (npc "~social"):
    {"h": the game hour, "fin": true on the hour's last line,
     "p":   [[id, x, y, where, place, flags, food, homeX, homeY, partner], ...]   where everyone is this hour
     "who": [[id, name, sex, age, ptype, to, cast, special, [7 traits], [[other, l, t, f], ...]], ...]
            who they are; the last list is Lua's own NPC relations, used once to seed pairs the graph doesn't know
     "e":   [[viewer, doer, deed], ...]}   NPC to NPC deeds Lua applied (So.deed): on-screen talk, help, fights
    where: h home, y yard, s street, t store, o houses, r road, f refuge, v visit, g hangout, d trader, q square
    flags: 1 awake, 2 calm, 4 lonely, 8 hungry, 16 scared, 32 grieving, 64 has a body, 128 not free for romance

Out, bridge calls "social" to the NPC (ZNS_SocialLife SL.fromEngine):
    {"k": "rel", "o": [ids], "l": [liking], "t": [trust], "f": [familiarity]}   its top relations, absolute numbers
    {"k": "pair", "o": id}, {"k": "split", "o": id}                            couples from causes (replaces R5)
    {"k": "met", "o": [ids]}                                                  off-screen meetings: rumours pass (R4, D8)
    {"k": "share", "o": id}                                                   a kind friend with food spare gives one
and a memory line (fact) to both for every status change the story tells.

S3 (12-14, docs/LANE_LWS3_2026-12-14.md): life choices together, only while the hour's last line says "s3": true (the
live flag npcSocialS3 on). In: presence fields 10 home quality (0..100, ZNS_HomeQuality) and 11 the zombie pressure at
home x100; "q": [query id, who ("*" = anyone), n] = the staff command /npcstories. Out, besides the S2 calls:
    {"k": "visit", "o": host, "r": "visit" | "comfort", "h": hours}   a real trip to a friend's home (R1, R6 for NPCs)
    {"k": "note", "o": host}                                         nobody was home: a note on the door
    {"k": "movein", "o": host, "w": why}                             it moves in (partners, or a lost home): C4, C5,
                                                                     why = "is safer" / "has more food" / ...
                                                                     So.moveIn's 24 h supplies rule
    {"k": "group", "o": [ids], "g": gid}, {"k": "ungroup", "g": gid, "w": why}   friends who look out for each other
    {"k": "clash", "o": id}                                          enemies at the same bare shelves: Lua plays the
                                                                     fight (hp, weapon, skill) and tells us the result
                                                                     as the deed npcBeatMe
    {"k": "split", "o": id, "w": why}                                a split has a reason now
    to "~social": {"k": "story", "l": [lines]} (Lua's story log, lane L8) and {"k": "stories", "q": id, "l": [lines]}
Hooks for lane L8 (NPCs ask a player first): ask_first(kind, a, b, why, gt) -> "go" | "wait" | "no" before a move-in
(None = go); hold_split(a, b, why, gt) -> True to hold a split a while. Lua has the same at its end (LT.askHook).
L8 (12-15, ask_first.py) fills them while the last line says "af": true: the call {"k": "ask", "c": kind, "o": b,
"w": why} asks Lua to ask a player first, and Lua's word comes back as a deed (askGo / askHold / askNo / askWait +
Move / Split), read before the appraisal events.

Rules kept from S1: no dice anywhere (ties use social_graph.tiebreak), never coins in the social model, the world's
id seeds each pair's chemistry, and the hour runs in slices under turn_budget.SOCIAL_MS.
"""

import logging

from . import appraisal as AP
from . import ask_first as AF
from . import cast as CAST
from . import protocol
from . import social_graph as SG
from . import town_life as TL
from . import turn_budget

log = logging.getLogger("zns_brain")

WHERE = {"h": "home", "y": "yard", "s": "street", "t": "store", "o": "houses", "r": "road", "f": "refuge",
         "v": "visit", "g": "hangout", "d": "trader", "q": "square"}
F_AWAKE, F_CALM, F_LONELY, F_HUNGRY, F_SCARED, F_GRIEVING, F_BODY, F_TAKEN = 1, 2, 4, 8, 16, 32, 64, 128
TRAITS = ("bravery", "kindness", "greed", "sociability", "tidiness", "curiosity", "patience")
SEX = {"f": "F", "m": "M", "F": "F", "M": "M"}
ATTRACT = {"any": "any", "men": "men", "women": "women", "m": "men", "f": "women"}

# Lua's NPC to NPC deeds (So.deed names: SD.DEEDS and the lanes that add to it) as appraisal events. viewer feels the
# deed about doer. "talk"/"wave" = the game saw them meet on-screen (town_life merges it into the hour's meeting).
# (kind, doer_first): doer_first True = a one-sided event doer -> viewer; False = symmetric. None = not an event.
DEED_KIND = {
    "met": ("talk", False), "chatted": ("talk", False), "neighbours": ("talk", False), "passed": ("wave", False),
    "visited": ("visit", False), "taughtMe": ("hangout", False), "hostedWell": ("hangout", False),
    "welcomedThem": ("hangout", False), "welcomedMe": ("hangout", False), "lsJam": ("hangout", False),
    "gathered": ("hangout", False), "sharedGreatNight": ("hangout", False), "birthdayWish": ("hangout", False),
    "welcomeNote": ("note", True),
    "sharedFood": ("shared_food", True), "crewShared": ("shared_food", True), "welcomeGiftNpc": ("shared_food", True),
    "birthdayGift": ("shared_food", True),
    "savedFromZombie": ("saved", True), "treatedMe": ("patched", True),
    "comforted": ("comforted", True), "honouredFriend": ("comforted", True),
    "argued": ("argued", False), "bdSnapped": ("argued", False),
    "crewStood": ("fought_together", False), "bdStoodBy": ("fought_together", False),
    "crewLeftBehind": ("left_behind", True), "crewMissed": ("stood_up", True),
    "livedTogether": None,
}
LONELY_SOCIAL = TL.LONELY_SOCIAL
REL_TOP = 10                  # = ZNS_SocialData SD.MAX_NPC_REL: the relations one NPC keeps in ModData
REL_TOP_S3 = 16               # S3 (decision 16): Lua keeps 16 while the Brain runs S3 (= SL.REL_MAX_S3)
REL_MIN_MOVE = 1.0            # a number has to move this much since we last sent it
SHARE_FOOD, SHARE_KIND = 3, 50   # = So.contact's kind friend: food 3+, kindness 50+, the other has none
MET_MAX = 6                   # off-screen meetings told to one NPC an hour (for rumours) at most
STORY_FACT_KINDS = {"friend", "close", "rival", "enemy", "together", "turned_down", "broke_up", "drifted",
                    "moved_in", "clash", "group", "group_end", "comforted", "note"}
# S3: life choices together
TRIP_H = 2                    # hours a visitor stays at a friend's home
TRIP_MAX_HOUR = 8             # trips started in one game hour at most (the rest go another hour)
TRIP_FROM, TRIP_TO = 16, 19   # lonely visits in the early evening (people are home by then), like the town sim
COMFORT_FROM, COMFORT_TO = 9, 17
LIFE_HOUR = 19                # once a game day at this hour: move-ins, take-ins, groups
MOVE_CONFIRM_H = 3            # a move-in Lua didn't make in this long is forgotten (it said no: not free, a player...)
ASK_REFUSED_DAYS = 7          # an L8 "no": the same change isn't proposed again for this long
STORY_LOG_MAX = 8             # story lines told to Lua's log an hour (lane L8's News page)
STORIES_MAX, STORIES_BYTES = 12, 2800   # /npcstories answer: lines and bytes at most (a line stays under 4096)
HOME_NEAR = 250               # = town_life.GROUP_TILES: friends this close count for a home's "people" part
SEED_MEETS = 6                # a pair seeded from Lua's numbers (familiarity 40+) counts as this many meetings
                              # (= appraisal.seed_tie for the people they knew before)
CALLS_PER_TURN = 40           # bridge calls sent in one Brain turn at most (a turn is ~0.1 s)
WHO_ASK_MAX = 64              # "who are these?" asked of Lua at most this many a turn
PLAN_SCORE = 0.5              # "see you here in two days": going there, as a mind option (L5's add_source hook)
PLAN_RANGE = 400              # tiles: farther than this it doesn't walk over for it (S3 makes real trips)
PLAN_NEAR = 6                 # already there


def flags_of(v):
    return int(v) if protocol.is_num(v) else 0


class SocialLife:
    """The game's social hour. bridge-free: it returns the calls and facts for the Brain to send."""

    def __init__(self, db, world=None):
        self.graph = SG.SocialGraph(db)
        self.people = {}            # npc id -> appraisal person dict
        self.world = world
        self.life = None            # TownLife, made on the first line (the world id is known by then)
        self.hour_h = None          # the game hour being collected
        self.pres = {}              # npc -> presence dict (this hour)
        self.ready = None           # (h, gt, presences) waiting to run
        self.seen_ev = set()        # this hour's deeds already passed on (pair + kind)
        self.sent_rel = {}          # (a, b) -> (l, t, f) last sent
        self.lua_partner = {}       # npc -> its partner in Lua (rec.soc.partner) or None
        self.asked_pair = {}        # pair key -> gt we asked Lua to pair them (reconciled from Lua's next word)
        self.place_xy = {}          # place key -> (x, y) where someone was at it (for arrangements)
        self.need_who = set()       # npcs seen in a presence before we knew who they are (asked from Lua)
        self.outbox = []            # calls waiting for the next turns (CALLS_PER_TURN a turn)
        self.phase = None           # where the hour being worked on is (tick): fade, begin, meet, finish, send
        self.hr = None              # that hour: {h, gt, pres, story0, change0}
        self.out = {"lines": 0, "bad": 0, "hours": 0, "meetings": 0, "rel": 0, "pair": 0, "split": 0, "met": 0,
                    "share": 0, "facts": 0, "seeded": 0, "visit": 0, "comfort": 0, "note": 0, "movein": 0,
                    "moved": 0, "group": 0, "ungroup": 0, "clash": 0, "stories": 0, "held": 0}
        # S3 (12-14)
        self.s3 = False             # the hour's last line said "s3" (Lua's live flag npcSocialS3)
        self.trips = {}             # visitor -> {"o": host, "r": reason, "u": until gt, "done": bool}
        self.comforted = {}         # npc -> the game day it last went to comfort someone
        self.home_place = {}        # npc -> its home's place key (seen at home)
        self.home_seen = {}         # npc -> (x, y) of the home whose rows were filled (home_known)
        self.moving = {}            # mover -> (host, why, gt): a move-in sent, the story waits for Lua to make it
        self.clash_start = {}       # pair key -> who started the fight we asked Lua to play
        self.refused = {}           # (kind, a, b) -> gt an L8 asker said no
        self.queries = []           # [(query id, who, n)] /npcstories asks waiting for the send phase
        self.ask_first = None       # lane L8: (kind, a, b, why, gt) -> "go" | "wait" | "no"; None = go
        self.hold_split = None      # lane L8: (a, b, why, gt) -> True = hold the split for now
        # lane L8 (ask_first.py, 12-15): Lua asks a player first; the hooks wait for its word. Only while the hour's
        # last line says "af" (else they say go, as before)
        self.af = False
        self.asker = AF.AskFirst(self)
        self.ask_first = self.asker.ask_first
        self.hold_split = self.asker.hold_split

    # ------------------------------------------------------------------ in
    def _life(self):
        if self.life is None:
            self.life = TL.TownLife(self.graph, self.people, place_name=self.place_name, public=self.public,
                                    world=self.world if self.world is not None else 0)
            self.life.load_state()
        return self.life

    @staticmethod
    def public(place):
        return place is not None and not str(place).startswith(("home:", "v:"))

    @staticmethod
    def place_name(place):
        return None             # the game's places have no names the story can use yet (S3: building names)

    def on_line(self, msg):
        """A `social` line. Returns True when it was used."""
        if not isinstance(msg, dict):
            return False
        h, gt = msg.get("h"), msg.get("gt")
        if not (protocol.is_int(h) and protocol.is_num(gt)):
            self.out["bad"] += 1
            return False
        self._life()
        self.out["lines"] += 1
        if self.hour_h != h:
            self.hour_h, self.pres, self.seen_ev = h, {}, set()
        for w in msg.get("who") or []:
            self._who(w, gt)
        for p in msg.get("p") or []:
            self._presence(p)
        for e in msg.get("e") or []:
            self._deed(e, gt)
        q = msg.get("q")
        if isinstance(q, list) and len(q) >= 3 and protocol.is_int(q[0]) and protocol.is_int(q[2]) and \
                protocol.is_str(q[1], protocol.MAX_ID) and len(self.queries) < 8:
            # who "*" = anyone (never an empty string on the wire)
            self.queries.append((q[0], "" if q[1] == "*" else q[1], max(1, min(STORIES_MAX, q[2]))))
        if msg.get("fin") is True:
            self.s3 = msg.get("s3") is True
            self.af = self.s3 and msg.get("af") is True     # lane L8
            self.ready = (h, gt, [self.pres[k] for k in sorted(self.pres)])
        return True

    def _who(self, w, gt):
        if not (isinstance(w, list) and len(w) >= 9 and protocol.is_str(w[0], protocol.MAX_ID)):
            self.out["bad"] += 1
            return
        npc = w[0]
        tr = w[8] if isinstance(w[8], list) else []
        p = self.people.get(npc) or {"id": npc, "state": {}}
        name = w[1] if protocol.is_str(w[1], protocol.MAX_ID) else npc
        p.update({"name": name, "first": name.split(" ")[0], "sex": SEX.get(w[2]),
                  "age": w[3] if protocol.is_num(w[3]) else None,
                  "ptype": w[4] if protocol.is_str(w[4], protocol.MAX_KIND) else "survivor",
                  "attract": ATTRACT.get(w[5], "any"), "trader": w[7] is True,
                  "traits": {k: (tr[i] if i < len(tr) and protocol.is_num(tr[i]) else 50)
                             for i, k in enumerate(TRAITS)}})
        cid = w[6] if protocol.is_str(w[6], protocol.MAX_ID) else None
        if cid is not None and CAST.design({"cast": cid, "name": name}) is not None:
            p["cast"] = cid
        else:
            p.pop("cast", None)
        self.people[npc] = p
        rels = w[9] if len(w) > 9 and isinstance(w[9], list) else []
        self._seed_from_lua(npc, rels, gt)
        self._seed_cast(npc, gt)

    def _seed_from_lua(self, npc, rels, gt):
        """Pairs the graph has never seen start from Lua's own numbers (a world that had S2 off until now)."""
        g = self.graph
        for r in rels[:REL_TOP]:
            if not (isinstance(r, list) and len(r) >= 4 and protocol.is_str(r[0], protocol.MAX_ID)):
                continue
            other = r[0]
            if other == npc or g.has(npc, other) or not all(protocol.is_num(x) for x in r[1:4]):
                continue
            row = g.get(npc, other, gt)
            row["liking"] = float(max(-100, min(100, r[1])))
            row["trust"] = float(max(-100, min(100, r[2])))
            row["familiarity"] = float(max(0, min(100, r[3])))
            row["meets"] = SEED_MEETS if row["familiarity"] >= 40 else 3 if row["familiarity"] >= AP.KNOWN_FAM else 1
            row["first_gt"] = gt - 14 * 86400 if row["familiarity"] >= 40 else gt
            row["last_reason"] = "knew them before (the game's numbers)"
            self._climb(npc, other, gt)
            self.sent_rel[(npc, other)] = (round(row["liking"]), round(row["trust"]), round(row["familiarity"]))
            self.out["seeded"] += 1

    def _seed_cast(self, npc, gt):
        """A cast member meets the people it knew before (its written ties) once both are in the world."""
        p = self.people.get(npc) or {}
        cid = p.get("cast")
        if cid is None:
            return
        by_cast = {q["cast"]: k for k, q in self.people.items() if q.get("cast")}
        cast = CAST.load()["cast"]
        for t in (cast.get(cid) or {}).get("ties") or []:
            other = by_cast.get(t.get("with"))
            if other is None or other == npc or self.graph.has(npc, other):
                continue
            AP.seed_tie(self.graph, npc, other, t.get("kind"), t.get("sees"), gt, self.people[other].get("home"))
            self._climb(npc, other, gt)
        # and the others who wrote a tie to this one, now that it is here
        for ocid, other in sorted(by_cast.items()):
            if other == npc:
                continue
            for t in (cast.get(ocid) or {}).get("ties") or []:
                if t.get("with") == cid and not self.graph.has(other, npc):
                    AP.seed_tie(self.graph, other, npc, t.get("kind"), t.get("sees"), gt, p.get("home"))
                    self._climb(other, npc, gt)

    def _climb(self, a, b, gt):
        """stranger -> acquaintance -> friend -> close, as their past says (the town sim's seed_ties)."""
        for _ in range(3):
            AP.restatus(self.graph, a, b, gt, why="knew them before")

    def _presence(self, p):
        if not (isinstance(p, list) and len(p) >= 9 and protocol.is_str(p[0], protocol.MAX_ID)
                and protocol.is_num(p[1]) and protocol.is_num(p[2])):
            self.out["bad"] += 1
            return
        npc = p[0]
        person = self.people.get(npc)
        if person is None:
            self.need_who.add(npc)  # who it is comes first: asked for (call "~social" who), sent with the next hour
            return
        f = flags_of(p[5])
        where = WHERE.get(p[3], "street")
        place = p[4] if protocol.is_str(p[4], protocol.MAX_ID) else None
        if where in ("yard", "street"):
            place = None
        st = person.setdefault("state", {})
        st["lonely"] = bool(f & F_LONELY)
        st["hungry"] = bool(f & F_HUNGRY)
        st["scared"] = bool(f & F_SCARED)
        st["grieving"] = bool(f & F_GRIEVING)
        person["taken"] = bool(f & F_TAKEN)
        person["food"] = p[6] if protocol.is_num(p[6]) else 0
        if protocol.is_num(p[7]) and protocol.is_num(p[8]):
            person["home"] = (p[7], p[8])
            if self.home_seen.get(npc) != person["home"] and self.life is not None:
                # S3 (S2 next step 6): kin, partners and old ties learn a home that became known after seeding
                self.home_seen[npc] = person["home"]
                self.life.home_known(npc, person["home"])
        else:
            person["home"] = None
        person["hq"] = p[10] if len(p) > 10 and protocol.is_num(p[10]) else None
        person["press"] = p[11] / 100.0 if len(p) > 11 and protocol.is_num(p[11]) else None
        partner = p[9] if len(p) > 9 and protocol.is_str(p[9], protocol.MAX_ID) else None
        self.lua_partner[npc] = partner
        if place is not None and place not in self.place_xy:
            if len(self.place_xy) > 2000:
                self.place_xy.clear()
            self.place_xy[place] = (p[1], p[2])
        if where == "home" and place is not None:
            self.home_place[npc] = place
        self.pres[npc] = {"npc": npc, "x": p[1], "y": p[2], "where": where, "place": place,
                          "awake": bool(f & F_AWAKE), "calm": bool(f & F_CALM), "body": bool(f & F_BODY)}

    def _deed(self, e, gt):
        if not (isinstance(e, list) and len(e) >= 3 and all(protocol.is_str(x, protocol.MAX_ID) for x in e[:3])):
            self.out["bad"] += 1
            return
        viewer, doer, deed = e[0], e[1], e[2]
        if deed == "npcBeatMe" and viewer in self.people and doer in self.people and viewer != doer:
            # S3: the fight we asked Lua to play (clash) ended: doer won. The story and the grudge, once
            k = SG.pair_key(doer, viewer)
            if (k, "beat") not in self.seen_ev:
                self.seen_ev.add((k, "beat"))
                self._life().clash_done(doer, viewer, self.clash_start.pop(k, doer), gt)
            return
        if self.asker is not None and self.asker.on_deed(viewer, doer, deed, gt):
            return                  # lane L8: Lua's word about an ask, not something one did to the other
        m = DEED_KIND.get(deed)
        if m is None or viewer == doer or viewer not in self.people or doer not in self.people:
            return
        kind, one_sided = m
        key = (doer, viewer, kind) if one_sided else (SG.pair_key(doer, viewer), kind)
        if key in self.seen_ev:
            return
        self.seen_ev.add(key)
        if kind in ("talk", "wave"):
            row = self.graph.peek(doer, viewer)
            # Lua's on-screen meeting of two who are still together from a meeting this morning: the hour's
            # presences count the time; no second appraisal (town_life's REPEAT_GAP_H)
            if row is not None and row["last_gt"] is not None and gt - row["last_gt"] < TL.REPEAT_GAP_H * 3600 \
                    and row["meets"] > 0:
                return
        self._life().add_event(kind, doer, viewer)

    # ------------------------------------------------------------------ the hour
    def tick(self, gt, budget_ms=turn_budget.SOCIAL_MS):
        """Work on the hour, one phase a Brain turn, under the budget. Returns (calls, facts): calls = [(npc, args)]
        for bridge "social" (CALLS_PER_TURN at most; the rest next turn), facts = [(npc, kind, text, who)] memory
        lines. Nothing until an hour is complete (Lua's fin). The phases:
            fade     Lua's couples into the graph, then the daily fading (a day a turn when the Brain was away)
            begin    the social states and the hour's candidate pairs
            meet     candidates into meetings and their appraisal, as far as the budget goes (several turns)
            finish   the shared events, romance, arrangements; couples, splits, off-screen meetings, shares
            send     the relations that moved, the story's memories, saving (graph, plans and notes)"""
        life = self.life
        if life is None:
            return [], []
        calls = []
        if self.need_who:
            ids = sorted(self.need_who)
            self.need_who = set()
            for i in range(0, min(len(ids), WHO_ASK_MAX), 16):        # bridge call lists hold 16 at most
                calls.append(("~social", {"k": "who", "o": ids[i:i + 16]}))
        facts = []
        if self.phase is None and self.ready is not None:
            h, hgt, pres = self.ready
            self.ready = None
            # story0 = 0: the last hour's send phase flushed the story, so what is here now came in with this
            # hour's lines (S3: a fight's result, npcBeatMe) and belongs to this hour's memories
            self.hr = {"h": h, "gt": hgt, "pres": pres, "story0": 0, "change0": len(life.ap.changes)}
            self._reconcile(hgt)
            self.phase = "fade"
        elif self.phase == "fade":
            if life.hour_fade(self.hr["gt"]):
                self.phase = "begin"
        elif self.phase == "begin":
            life.hour_begin(self.hr["pres"], self.hr["gt"])
            self.phase = "meet"
        elif self.phase == "meet":
            budget = turn_budget.TurnBudget(budget_ms)
            if life.hour_run(budget) and life.hour_appraise(budget):
                self.phase = "finish"
        elif self.phase == "finish":
            hgt = self.hr["gt"]
            met = life.hour_finish()
            self.out["hours"] += 1
            self.out["meetings"] += len(met)
            self._couples(hgt, self.hr["change0"], calls)
            self._met_calls(met, self.hr["pres"], calls)
            self._shares(met, calls)
            self.hr["met"] = met
            self.phase = "life" if self.s3 else "send"
        elif self.phase == "life":
            self._life_hour(self.hr["gt"], self.hr["pres"], self.hr["met"], calls)
            # once a day the groups get a Brain turn of their own (they read the shared history)
            self.phase = "groups" if int(self.hr["gt"] // 3600) % 24 == LIFE_HOUR else "send"
        elif self.phase == "groups":
            self._groups_hour(self.hr["gt"], self.hr["pres"], calls)
            self.phase = "send"
        elif self.phase == "send":
            self._rel_calls(calls)
            facts = self._story_facts(self.hr["story0"])
            if self.s3:
                self._story_log(self.hr["story0"], calls)
            self.graph.flush()
            life.save_state()
            if int(self.hr["gt"] // 3600) % 24 == 0:
                self.graph.prune(self.hr["gt"])
            self.phase, self.hr = None, None
        if self.queries and self.phase is None:
            self._answer_queries(calls)
        if self.asker is not None:
            calls.extend(self.asker.take_calls())      # lane L8: "ask a player first" to Lua
        return self._send(calls), facts

    def _send(self, calls):
        """At most CALLS_PER_TURN calls a turn (the bridge keeps 300 unread lines): the rest wait for the next."""
        self.outbox.extend(calls)
        now, self.outbox = self.outbox[:CALLS_PER_TURN], self.outbox[CALLS_PER_TURN:]
        return now

    @property
    def busy(self):
        """Work waiting: an hour to run, one being run, or calls still to send."""
        return self.ready is not None or self.phase is not None or bool(self.outbox)

    def _reconcile(self, gt):
        """Lua is the truth for who is a couple now: a pair Lua made before S2 joins the graph as partners; a pair we
        asked for that Lua didn't make (one wasn't free after all) goes back to friends; a pair Lua split is split."""
        g = self.graph
        for a, b in sorted(self.lua_partner.items()):
            if b is None or b not in self.people:
                continue
            if g.status(a, b) != "partner" and self.lua_partner.get(b) == a:
                for v, o in ((a, b), (b, a)):
                    r = g.get(v, o, gt)
                    if not r["meets"]:
                        # a couple the graph never saw together (a world that had S2 off): they cleared Lua's couple
                        # line to pair, so they start at it, not at nothing (else the first hour would split them)
                        r["liking"] = max(r["liking"], float(AP.YES_LIKING))
                        r["trust"] = max(r["trust"], float(AP.YES_TRUST))
                        r["familiarity"] = max(r["familiarity"], 60.0)
                        r["meets"] = SEED_MEETS
                        r["first_gt"] = gt
                    r["status"], r["status_gt"], r["last_reason"] = "partner", gt, "a couple already"
                    g.touch(v, o)
        for a in sorted(self.people):
            b = g.partner_of(a)
            if b is None or a > b or a not in self.lua_partner or b not in self.lua_partner:
                continue
            if self.lua_partner.get(a) == b:
                self.asked_pair.pop(SG.pair_key(a, b), None)
                continue
            asked = self.asked_pair.get(SG.pair_key(a, b))
            if asked is not None and gt - asked < 2 * 3600:
                continue            # Lua hasn't answered yet
            self.asked_pair.pop(SG.pair_key(a, b), None)
            for v, o in ((a, b), (b, a)):
                r = g.get(v, o, gt)
                r["status"] = "friend"
                r["status"], r["status_gt"], r["last_reason"] = AP.status_for(r, gt), gt, "not a couple in the game"
                g.touch(v, o)

    def _couples(self, gt, n_change, calls):
        """New couples and splits of this hour (the appraisal's status changes) as pair / split calls."""
        for c in self.life.ap.changes[n_change:]:
            _gt, v, o, old, new = c[:5]
            if v > o:
                continue            # once per pair
            if new == "partner" and old != "partner":
                calls.append((v, {"k": "pair", "o": o}))
                self.asked_pair[SG.pair_key(v, o)] = gt
                self.out["pair"] += 1
            elif old == "partner" and new != "partner":
                calls.append((v, {"k": "split", "o": o}))
                self.out["split"] += 1
        del self.life.ap.changes[:]
        for a in sorted(self.people):
            b = self.graph.partner_of(a)
            if b is None or a > b:
                continue
            ra, rb = self.graph.peek(a, b), self.graph.peek(b, a)
            if ra is None or rb is None or (ra["liking"] >= AP.BREAKUP_LIKING and rb["liking"] >= AP.BREAKUP_LIKING):
                continue
            why = self.life.split_reason(a, b, gt)          # S3: a split has a reason both remember
            if self.hold_split is not None and self.hold_split(a, b, why, gt):
                self.out["held"] += 1
                continue                                    # lane L8: they asked someone first; not yet
            if self.life.ap.break_up_check(a, b, gt):
                calls.append((a, {"k": "split", "o": b, "w": why[:protocol.MAX_ID]}))
                self.life.say(gt, a, b, "broke_up", self.life.split_line(a, b, why))
                self.out["split"] += 1
        del self.life.ap.changes[:]

    def _met_calls(self, met, pres, calls):
        """Meetings where neither had a body (the game didn't play them): rumours pass in Lua (ZNS_Gossip)."""
        pos = {p["npc"]: p for p in pres}
        told = {}
        for a, b, where, place, kinds in met:
            if not kinds or where == "event":
                continue            # still together from earlier, or an event Lua already played
            if (pos.get(a) or {}).get("body") and (pos.get(b) or {}).get("body"):
                continue            # on-screen: ZNS_Social played it (scene, gossip) already
            lst = told.setdefault(a, [])
            if len(lst) < MET_MAX:
                lst.append(b)
        for a in sorted(told):
            calls.append((a, {"k": "met", "o": told[a]}))
            self.out["met"] += 1

    def _shares(self, met, calls):
        """A kind friend with food to spare gives one to a friend who has none (So.contact's share, now from a real
        meeting). Lua checks the food again and plays the deed, which comes back as shared_food next hour."""
        done = set()
        for a, b, where, place, kinds in met:
            if not kinds or self.graph.mutual(a, b) not in SG.GOOD:
                continue
            for giver, taker in ((a, b), (b, a)):
                pg, pt = self.people.get(giver) or {}, self.people.get(taker) or {}
                if giver in done or taker in done:
                    continue
                if (pg.get("food") or 0) >= SHARE_FOOD and (pt.get("food") or 0) == 0 and \
                        AP.trait(pg, "kindness") >= SHARE_KIND:
                    calls.append((giver, {"k": "share", "o": taker}))
                    done.update((giver, taker))
                    self.out["share"] += 1

    def _rel_calls(self, calls):
        """Each NPC's top relations (by strength) whose numbers moved since we last sent them, absolute."""
        g = self.graph
        changed = sorted({a for a, _b in g.dirty if a in self.people})    # rows written this hour (before flush)
        for a in changed:
            others = [b for b in g.known(a) if b in self.people]
            if not others:
                continue
            others.sort(key=lambda b: (-(abs(g.rows[(a, b)]["liking"]) + abs(g.rows[(a, b)]["trust"]) +
                                         g.rows[(a, b)]["familiarity"]), b))
            top = []
            for b in others[:(REL_TOP_S3 if self.s3 else REL_TOP)]:
                r = g.rows[(a, b)]
                now = (round(r["liking"]), round(r["trust"]), round(r["familiarity"]))
                last = self.sent_rel.get((a, b))
                if r["status"] == "stranger" and r["familiarity"] < 1:
                    continue
                if last is not None and all(abs(x - y) < REL_MIN_MOVE for x, y in zip(now, last)):
                    continue
                top.append((b, now))
            if not top:
                continue
            for b, now in top:
                self.sent_rel[(a, b)] = now
            calls.append((a, {"k": "rel", "o": [b for b, _ in top], "l": [n[0] for _, n in top],
                              "t": [n[1] for _, n in top], "f": [n[2] for _, n in top]}))
            self.out["rel"] += 1

    def _story_facts(self, n_story):
        """The hour's story lines as memories for both (the talk window and the diary read them)."""
        facts = []
        for gt, a, b, kind, text in self.graph.new_story[n_story:]:
            if kind not in STORY_FACT_KINDS or not text:
                continue
            line = text.split(": ", 1)[-1]
            for npc, who in ((a, b), (b, a)):
                if npc in self.people:
                    facts.append((npc, "social", line[:protocol.MAX_TEXT], who))
        self.out["facts"] += len(facts)
        return facts

    # ------------------------------------------------------------------ S3 (12-14): life choices together
    def home_parts(self, npc):
        """Its home in parts (town_life.move_in_choice's reason): safety from ZNS_HomeQuality's score and the zombie
        pressure at home, food from its stock, people = friends living within HOME_NEAR tiles."""
        p = self.people.get(npc) or {}
        home = p.get("home")
        if home is None:
            return {"safety": -100.0, "food": 0.0, "people": 0.0}
        hq = p.get("hq")
        press = p.get("press")
        safety = (hq if hq is not None else 40) * 0.25 + 10 - (press if press is not None else 1.0) * 5
        near = 0
        for o in self.graph.friends_of(npc):
            oh = (self.people.get(o) or {}).get("home")
            if oh is not None and (oh[0] - home[0]) ** 2 + (oh[1] - home[1]) ** 2 <= HOME_NEAR * HOME_NEAR:
                near += 1
        return {"safety": safety, "food": float(min(p.get("food") or 0, 15)), "people": near * 3.0}

    def home_score(self, npc):
        return sum(self.home_parts(npc).values())

    def _big(self, kind, a, b, why, gt, calls):
        """A big life change (a move-in): lane L8's asker first when there is one. True when it was sent."""
        if self.refused.get((kind, a, b)) is not None and gt - self.refused[(kind, a, b)] < ASK_REFUSED_DAYS * 86400:
            return False
        verdict = "go"
        if self.ask_first is not None:
            verdict = self.ask_first(kind, a, b, why, gt) or "go"
        if verdict == "no":
            self.refused[(kind, a, b)] = gt
            return False
        if verdict != "go":
            self.out["held"] += 1
            return False                    # "wait": asked again at the next daily look
        if kind == "movein":
            calls.append((a, {"k": "movein", "o": b, "w": why[:protocol.MAX_ID]}))
            self.moving[a] = (b, why, gt)
            self.out["movein"] += 1
        return True

    def _life_hour(self, gt, pres, met, calls):
        """The hour's life choices (S3), after the meetings: visits that arrived (a note when nobody was home, a
        comforter who found the griever), new trips, feud fights, and once a day move-ins, take-ins and groups."""
        life = self.life
        pos = {p["npc"]: p for p in pres}
        hod = int(gt // 3600) % 24
        day = int(gt // 86400)
        # moves Lua made (its home is the host's now): the story; one it didn't make is forgotten
        for mover in sorted(self.moving):
            host, why, sent = self.moving[mover]
            pm, ph = self.people.get(mover) or {}, self.people.get(host) or {}
            if pm.get("home") is not None and pm.get("home") == ph.get("home"):
                del self.moving[mover]
                self.out["moved"] += 1
                pos_w = {"F": "Her", "M": "His"}.get(ph.get("sex"), "Their")
                if why == "lost home":
                    t = "%s lost %s home and moved in with %s." % (
                        TL.first(pm), {"F": "her", "M": "his"}.get(pm.get("sex"), "their"), TL.first(ph))
                else:
                    t = "%s moved in with %s. %s place %s." % (TL.first(pm), TL.first(ph), pos_w, why)
                life.say(gt, mover, host, "moved_in", t)
            elif gt - sent > MOVE_CONFIRM_H * 3600:
                del self.moving[mover]
        # 1. trips under way: did the visitor find anyone home?
        for v in sorted(self.trips):
            t = self.trips[v]
            host = t["o"]
            if gt > t["u"] or host not in self.people or v not in self.people:
                del self.trips[v]
                continue
            pv, ph = pos.get(v), pos.get(host)
            if t.get("done") or pv is None or pv["where"] != "visit":
                continue                    # not there yet (or Lua said the way was too dangerous)
            t["done"] = True
            home_here = ph is not None and ph["where"] in ("home", "yard") and (
                ph["place"] == pv["place"] or (ph["x"] - pv["x"]) ** 2 + (ph["y"] - pv["y"]) ** 2 <= 144)
            if home_here:
                if t["r"] == "comfort":
                    self.out["comfort"] += 1
                    life.event_now("comforted", v, host, gt, place=pv["place"], text="%s sat with %s through the "
                                   "worst of it." % (TL.first(self.people.get(v)), TL.first(self.people.get(host))))
                continue                    # a visit: the hour's meeting at the host's home did the rest
            life.missed_visit(v, host, gt)
            if t["r"] == "visit" and life.may_note(v, host, gt):
                life.note_left(v, host, gt, self.home_place.get(v),
                               "%s came by %s's place. Nobody was home, so %s left a note on the door: come by "
                               "tomorrow." % (TL.first(self.people.get(v)), TL.first(self.people.get(host)),
                                              TL.she(self.people.get(v))))
                calls.append((v, {"k": "note", "o": host}))
                self.out["note"] += 1
        # 2. new trips: comfort a griever by day, see a friend when lonely in the early evening
        grievers = sorted(n for n, p in pos.items()
                          if ((self.people.get(n) or {}).get("state") or {}).get("grieving"))
        started = 0
        for p in pres:
            if started >= TRIP_MAX_HOUR:
                break
            n = p["npc"]
            person = self.people.get(n) or {}
            if n in self.trips or n in self.moving or person.get("trader") or not p["awake"] or not p["calm"] or \
                    p["where"] not in ("home", "yard") or person.get("home") is None:
                continue
            host, reason = None, None
            if grievers and COMFORT_FROM <= hod <= COMFORT_TO and self.comforted.get(n) != day:
                g_id = life.comfort_choice(n, [x for x in grievers if (self.people.get(x) or {}).get("home")])
                if g_id is not None:
                    host, reason = g_id, "comfort"
                    self.comforted[n] = day
            if host is None and TRIP_FROM <= hod <= TRIP_TO and (person.get("state") or {}).get("lonely"):
                ch = life.visit_choice(n, 0, gt, reachable=lambda b: b in pos and b not in self.trips and
                                       (self.people.get(b) or {}).get("home") is not None)
                if ch is not None:
                    host, reason = ch[0], "visit"
            if host is None:
                continue
            calls.append((n, {"k": "visit", "o": host, "r": reason, "h": TRIP_H}))
            self.trips[n] = {"o": host, "r": reason, "u": gt + (TRIP_H + 2) * 3600, "done": False}
            self.out["visit"] += 1
            started += 1
        # 3. feuds: enemies at the same bare shelves, both away from players (Lua plays the fight)
        for a, b, where, place, kinds in met:
            if not kinds or where == "event" or not place or not str(place).startswith("b:"):
                continue
            pa, pb = pos.get(a) or {}, pos.get(b) or {}
            if pa.get("body") or pb.get("body"):
                continue
            short = any(((self.people.get(x) or {}).get("state") or {}).get("hungry") for x in (a, b))
            c = life.clash_choice(a, b, gt, short, lambda x: 0)
            if c is None:
                continue
            _w, _l, starter = c
            k = SG.pair_key(a, b)
            life.clashed[k] = gt
            self.clash_start[k] = starter
            calls.append((starter, {"k": "clash", "o": b if starter == a else a}))
            self.out["clash"] += 1
        # 4. once a day: partners living apart move in together; a lost home is taken in; groups
        # lane L8: a move-in a player said yes to (or left to them) goes the next hour, not the next daily look
        if self.asker is not None:
            for a, b, why in self.asker.ready_moves(gt):
                if a in pos and b in pos and a not in self.moving and b not in self.moving:
                    self._big("movein", a, b, why, gt, calls)
        if hod != LIFE_HOUR:
            return
        done = set()
        for a in sorted(self.people):
            b = self.graph.partner_of(a)
            if b is None or SG.pair_key(a, b) in done or a not in pos or b not in pos:
                continue
            done.add(SG.pair_key(a, b))
            ha, hb = (self.people.get(a) or {}).get("home"), (self.people.get(b) or {}).get("home")
            if ha is None or hb is None or ha == hb or a in self.moving or b in self.moving:
                continue
            ch = life.move_in_choice(a, b, self.home_score, gt, self.home_parts)
            if ch is not None:
                self._big("movein", ch[0], ch[1], ch[2], gt, calls)
        for n in sorted(pos):
            person = self.people.get(n) or {}
            if person.get("home") is not None or person.get("trader") or n in self.moving:
                continue
            who = life.take_in_choice(n, lambda b: b in pos and (self.people.get(b) or {}).get("home") is not None)
            if who is not None:
                self._big("movein", n, who, "lost home", gt, calls)

    def _groups_hour(self, gt, pres, calls):
        """Once a day (its own Brain turn): friends who look out for each other, and groups that ended."""
        alive = sorted(p["npc"] for p in pres)
        formed, ended = self.life.group_hour(gt, lambda x: (self.people.get(x) or {}).get("home"), alive=alive)
        for gid, ms, lead in formed:
            calls.append((lead, {"k": "group", "o": ms[:16], "g": gid[:protocol.MAX_ID]}))
            self.out["group"] += 1
        for gid, ms, why in ended:
            if ms and ms[0] in self.people:
                calls.append((ms[0], {"k": "ungroup", "g": gid[:protocol.MAX_ID], "w": why[:protocol.MAX_ID]}))
                self.out["ungroup"] += 1

    def _story_log(self, n_story, calls):
        """The hour's story lines for Lua's own log (lane L8's "what happened around here" page): STORY_LOG_MAX."""
        lines, ids = [], []
        for gt, a, b, kind, text in self.graph.new_story[n_story:]:
            if kind not in STORY_FACT_KINDS or not text or len(lines) >= STORY_LOG_MAX:
                continue
            lines.append(text[:protocol.MAX_TEXT])
            ids.append(a if protocol.is_str(a, protocol.MAX_ID) else "~")      # never "" on the wire
        if lines:
            calls.append(("~social", {"k": "story", "l": lines, "o": ids}))

    def find_person(self, who):
        """A staff name for someone: an id, a full name or a first name (case ignored). The id or None."""
        if not who:
            return None
        if who in self.people:
            return who
        low = who.lower()
        for k in sorted(self.people):
            p = self.people[k]
            if (p.get("name") or "").lower() == low:
                return k
        for k in sorted(self.people):
            if (self.people[k].get("first") or "").lower() == low:
                return k
        return None

    def _answer_queries(self, calls):
        """/npcstories: the last lines of the story log (about someone, or anyone), under the line limit."""
        for qid, who, n in self.queries:
            npc = self.find_person(who) if who else None
            rows = self.graph.recent_stories(npc, n) if (npc is not None or not who) else []
            lines, size = [], 0
            for row in reversed(rows):              # the newest first fit; then shown oldest first
                t = row[4][:protocol.MAX_TEXT]
                if size + len(t) > STORIES_BYTES:
                    break
                lines.append(t)
                size += len(t)
            lines.reverse()
            if who and npc is None:
                lines = ["Nobody called %s in the Brain's story log." % who[:40]]
            calls.append(("~social", {"k": "stories", "q": qid, "l": lines}))
            self.out["stories"] += 1
        self.queries = []

    # ------------------------------------------------------------------ a mind option (mind.add_source "town_life")
    def options(self, mind, npc, rec, ctx, gt, snaps):
        """An arrangement due ("see you here in two days", town_life.arrange): go to the place. Only for an NPC with
        a body, calm, by day, and only while the social hour runs (the switch on); otherwise nothing."""
        life = self.life
        if life is None or not isinstance(rec, dict) or ctx.get("far") or (ctx.get("danger") or 0) >= 0.2:
            return []
        x, y = rec.get("x"), rec.get("y")
        if not (protocol.is_num(x) and protocol.is_num(y)) or not protocol.is_num(gt):
            return []
        t = self.trips.get(npc)
        if t is not None and not t.get("done") and gt <= t["u"]:
            # S3: on its way to a friend's home (a visit, or to sit with a griever): walk there
            home = (self.people.get(t["o"]) or {}).get("home")
            if home is not None:
                d2 = (home[0] - x) ** 2 + (home[1] - y) ** 2
                if PLAN_NEAR * PLAN_NEAR < d2 <= PLAN_RANGE * PLAN_RANGE:
                    who = TL.first(self.people.get(t["o"]))
                    what = ("sitting with %s" if t["r"] == "comfort" else "seeing %s") % who
                    return [{"name": "GO_TO", "score": PLAN_SCORE, "p": {"x": home[0], "y": home[1]},
                             "x": home[0], "y": home[1], "why": ("own", {"thing": what[:protocol.MAX_ID]}),
                             "src": "town_life"}]
        for other, place, _pgt in life.plans_due(npc, gt):
            xy = self.place_xy.get(place)
            if xy is None:
                continue
            d2 = (xy[0] - x) ** 2 + (xy[1] - y) ** 2
            if d2 <= PLAN_NEAR * PLAN_NEAR or d2 > PLAN_RANGE * PLAN_RANGE:
                continue
            who = TL.first(self.people.get(other))
            return [{"name": "GO_TO", "score": PLAN_SCORE, "p": {"x": xy[0], "y": xy[1]}, "x": xy[0], "y": xy[1],
                     "why": ("own", {"thing": ("meeting %s, as we said" % who)[:protocol.MAX_ID]}),
                     "src": "town_life"}]
        return []

    def forget(self, npc):
        """A record that left the world for good (Lua's `left`): its rows go (the dead are remembered)."""
        self.people.pop(npc, None)
        self.pres.pop(npc, None)
        self.lua_partner.pop(npc, None)
        self.trips.pop(npc, None)
        self.moving.pop(npc, None)
        self.graph.forget_npc(npc)
        if self.asker is not None:
            self.asker.forget(npc)
