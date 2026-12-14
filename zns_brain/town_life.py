"""NPC to NPC life, hour by hour (Living World S1, 12-12; LIVING_WORLD_V2 Part 2B.2-2B.4 and 2B.6).

TownLife ties the pieces together for the Brain (and for the offline town sim, python/engine_bench/town_sim.py):
- meetings.Opportunities: who crossed whom this hour (real co-location, never a coin), in budgeted slices;
- appraisal.Appraiser: what the meeting and what happened in it did to both of them (thresholds, never coins);
- the life choices that come from those numbers (2B.4), as plain answers the caller acts on: who a lonely NPC visits,
  who comforts a griever, who moves in with whom and why, who a starving, greedy NPC robs;
- a story line for every status change and big moment (social_graph.story).

S1 (12-12) was the Brain and the offline harness. S2 (12-14, social_life.py) wires it to the game: Lua's hourly
presences and NPC to NPC deeds come in, relations, couples and off-screen meetings go back; the hour runs in budgeted
slices (hour_begin / hour_run / hour_finish) and the plans and notes are saved (save_state / load_state). S3 turns
the choices into real trips and moves.
"""

from . import appraisal as AP
from . import meetings as MT
from . import social_graph as SG

BASE_KIND = {"visit": "visit", "hangout": "hangout", "refuge": "sheltered", "road": "travelled"}
REPEAT_GAP_H = 10             # the same two together again within this: one long meeting, not a new one
# life choices (2B.4): thresholds
LONELY_SOCIAL = 35            # a social need under this: lonely, sets out to see someone it knows
VISIT_MIN_LIKING = 15
SEEK_LIKING = 8               # someone it liked at least this much is worth going back for
ARRANGE_LIKING = 3            # two who both enjoyed the talk (one of them lonely) agree to meet again
ARRANGE_DAYS = 2              # ... at the same place, this many days later, the same hour
ARRANGE_WINDOW_H = 3          # they wait this long for each other
MAX_PLANS = 2                 # arrangements one NPC keeps at once
BUSY_FRIENDS = 2              # this many friends: a full social life
NOTE_STORY_DAYS = 5           # a note on the same door makes a story line at most this often
NOTE_GAP_DAYS = 7             # one NPC writes a note at most this often (most just come back another day)
NOTE_PAIR_DAYS = 10           # and to the same door at most this often
NOTE_LIKING = 30              # and only to someone it likes at least this much (a friend, not a face)
MISSED_DAYS = 7               # a visit that found nobody home: that hour of the day isn't tried again this long
MISSED_HOURS = 1              # ... within this many hours of the same time of day (it learned their routine)
COMFORT_LIKING = 25           # a friend at least this fond goes to sit with a griever
MOVE_IN_DAYS = 5              # partners this long together before one moves in
MOVE_IN_LIKING = 60
MOVE_IN_BETTER = 8            # one home must score this much better (safer, fuller, nearer their people)
LOST_HOME_LIKING = 30         # who takes in someone whose home was overrun: kin, a partner or a friend this fond
THEFT_GREED = 60              # a starving NPC this greedy (or this unkind) takes food from someone it dislikes
THEFT_UNKIND = 35
THEFT_HUNGRY_DAYS = 1.0
# S3 (12-14): life choices together. All thresholds, never coins; ties via social_graph.tiebreak.
FEUD_AVOID_DAYS = 10          # an enemy met at a place this recently: it keeps away from that place
CLASH_FEAR = 15               # a grudge-holder this afraid of the other doesn't start anything
CLASH_BRAVERY = 30            # ... and one this timid never does
CLASH_GAP_DAYS = 4            # the same two come to blows at most this often
GROUP_MIN, GROUP_MAX = 3, 6   # friends who look out for each other: a group of this many
GROUP_TILES = 250             # their homes this close to each other's
GROUP_LEAD = 110              # one of them leads: sociability + bravery at least this
GROUP_HARD_DAYS = 14          # they went through something together this recently (a fight, a horde, a shortage)
GROUP_HARD_KINDS = ("fought_together", "survived_horde", "sheltered", "saved", "shared_food", "patched")
SPLIT_LOOK_DAYS = 21          # why a couple split: what went wrong between them this recently
MOVE_WHY = {"safety": "is safer", "food": "has more food", "people": "is nearer their friends"}   # "Her place ..."


def first(p):
    return (p or {}).get("first") or (p or {}).get("name") or (p or {}).get("id") or "someone"


def she(p):
    return {"F": "she", "M": "he"}.get((p or {}).get("sex"), "they")


def her(p):
    return {"F": "her", "M": "him"}.get((p or {}).get("sex"), "them")


def day_line(gt, text):
    return "Day %d: %s" % (int(gt // 86400) + 1, text)


class TownLife:
    def __init__(self, graph, people, place_name=None, public=None, world=0):
        self.graph = graph
        self.people = people
        self.public = public or (lambda place: place is not None and not str(place).startswith("home:"))
        self.plans = {}           # pair key -> {"gt", "place", "came": set()}: "see you here in two days"
        self.noted = {}           # pair key -> game time of the last note on a door the story told
        self.note_by = {}         # writer -> game time of its last note
        self.note_to = {}         # pair key -> game time of the last note between them
        self.missed = {}          # (visitor, host) -> game time it last found nobody home (S2 item 4)
        self.clashed = {}         # pair key -> game time they last came to blows (S3)
        self.groups = {}          # group id -> {"m": [members], "lead": id, "gt": formed} (S3: friends who stick together)
        self.ap = AP.Appraiser(graph, people, world=world)
        self.op = MT.Opportunities(graph, people)
        self.place_name = place_name or (lambda place: None)
        self.last_fade_day = None
        self.counts = {"meetings": 0, "appraisals": 0, "asks": 0, "yes": 0}
        self.pending = {}         # (a, b) -> [kinds] waiting for this hour's meetings

    # ------------------------------------------------------------------ words
    def at(self, place):
        n = self.place_name(place)
        return (" " + n) if n else ""

    def say(self, gt, a, b, kind, text):
        self.graph.story(gt, a, b, kind, day_line(gt, text))

    def mutual_line(self, gt, a, b, old, new, kinds, place):
        pa, pb = self.people.get(a), self.people.get(b)
        A, B = first(pa), first(pb)
        at = self.at(place)
        if new == "acquaintance" and old == "stranger":
            return self.say(gt, a, b, "met", "%s and %s got to know each other%s." % (A, B, at))
        if new == "friend" and old in ("stranger", "acquaintance"):
            if "survived_horde" in kinds:
                t = "%s and %s got through the horde together%s. They are friends now." % (A, B, at)
            elif "saved" in kinds:
                t = "%s pulled %s out of trouble%s. %s won't forget it. They are friends now." % (A, B, at, B)
            elif "fought_together" in kinds:
                t = "%s and %s held off zombies%s together. %s trusts %s now." % (A, B, at, B, A)
            elif "shared_food" in kinds:
                t = "%s shared food with %s%s when %s had none. They are friends now." % (A, B, at, she(pb))
            elif "comforted" in kinds:
                t = "%s sat with %s through the worst of it. They are friends now." % (A, B)
            elif "visit" in kinds:
                t = "%s and %s are friends now. They keep visiting each other." % (A, B)
            else:
                t = "%s and %s are friends now. They kept running into each other%s." % (A, B, at)
            return self.say(gt, a, b, "friend", t)
        if new == "close":
            return self.say(gt, a, b, "close", "%s and %s are close now. They'd trust each other with anything."
                            % (A, B))
        if new == "rival" and old not in ("enemy",):
            why = {"argued": "an argument%s" % at, "talk": "words in the street", "stole": "a theft"}.get(
                (kinds or ["talk"])[-1], "one bad meeting too many")
            return self.say(gt, a, b, "rival", "%s and %s can't stand each other now. It started with %s."
                            % (A, B, why))
        if new == "enemy":
            return self.say(gt, a, b, "enemy", "%s and %s are enemies now." % (A, B))
        if old in SG.GOOD and new in ("acquaintance", "stranger"):
            return self.say(gt, a, b, "drifted", "%s and %s drifted apart." % (A, B))
        return None

    # ------------------------------------------------------------------ the hour
    def add_event(self, kind, a, b):
        """Something the world says happened between a and b this hour (doer first), appraised with their meeting.
        A pair the world puts together this way always meets (they went through it side by side)."""
        self.pending.setdefault((a, b), []).append(kind)

    def hour(self, presences, gt, budget=None, places=None):
        """Meetings for this hour, their appraisal, romance and story lines. Returns the meetings
        [(a, b, where, place, kinds)]. Shared events added with add_event are appraised with their pair's meeting.
        The whole hour in one go (the town sim, tests); the game spreads it over Brain turns with hour_begin,
        hour_run (call again while it returns False) and hour_finish (S2, 12-14)."""
        self.hour_begin(presences, gt)
        self.hour_run(budget)
        return self.hour_finish()

    def hour_fade(self, gt):
        """The daily fading: one game day not yet faded, if any (the game calls it a turn at a time, so a Brain that
        was away for days catches up without one long turn). True when it is caught up."""
        g = self.graph
        day = int(gt // 86400)
        if self.last_fade_day is None:
            self.last_fade_day = day
        if day <= self.last_fade_day:
            return True
        d = self.last_fade_day + 1
        g.fade_day(d * 86400.0, lambda n: (self.people.get(n) or {}).get("ptype"))
        seen = set()
        for a in sorted(self.people):
            for b in g.known(a):
                k = SG.pair_key(a, b)
                if k not in seen:
                    seen.add(k)
                    self._restatus_pair(k[0], k[1], d * 86400.0, ["time"], None)
        self.last_fade_day = d
        return d >= day

    def hour_begin(self, presences, gt):
        """The daily fading (once a game day), the social states and this hour's candidate pairs."""
        while not self.hour_fade(gt):
            pass
        self.note_states(presences)
        self.op.start(presences, gt)
        self._hour = {"gt": gt, "presences": presences, "met": []}

    def hour_run(self, budget=None):
        """Turn candidates into meetings until the budget is out. True when the hour's queue is done."""
        if getattr(self, "_hour", None) is None:
            return True
        self._hour["met"].extend(self.op.run(budget))
        return not self.op.more

    def hour_appraise(self, budget=None):
        """Appraise the hour's meetings in order until the budget is out (at least one a call). True when all are."""
        hr = getattr(self, "_hour", None)
        if hr is None:
            return True
        g = self.graph
        gt, met = hr["gt"], hr["met"]
        hr.setdefault("i", 0)
        hr.setdefault("out", [])
        out = hr["out"]
        first = True
        while hr["i"] < len(met):
            if not first and budget is not None and budget.out():
                return False
            first = False
            a, b, where, place = met[hr["i"]]
            hr["i"] += 1
            row = g.peek(a, b)
            if row is not None and row["last_gt"] is not None and gt - row["last_gt"] < REPEAT_GAP_H * 3600 \
                    and (a, b) not in self.pending and (b, a) not in self.pending and row["meets"] > 0:
                for v, o in ((a, b), (b, a)):          # still together: time counts, no new appraisal
                    r = g.get(v, o)
                    r["hours_together"] = round(r["hours_together"] + 1, 2)
                    g.touch(v, o)
                out.append((a, b, where, place, []))
                continue
            kinds = [self.base_kind(a, b, where)]
            one = []
            for d, r in ((a, b), (b, a)):           # one-sided events keep their doer first
                for kind in self.pending.pop((d, r), []):
                    if kind in ("talk", "wave"):
                        # the game saw them talk (S2: an on-screen meeting): it is this meeting, not a second one
                        if kind == "talk" and kinds[0] == "wave":
                            kinds[0] = "talk"
                        continue
                    if AP.EVENTS.get(kind, {}).get("sym", True):
                        kinds.append(kind)
                    else:
                        one.append((d, r, kind))
            self._meet(a, b, gt, kinds, place, one)
            out.append((a, b, where, place, kinds + [k for _, _, k in one]))
        return True

    def hour_finish(self):
        """Appraise the hour's meetings (what hour_appraise left), the shared events, romance, arrangements.
        Returns the meetings."""
        self.hour_appraise(None)
        hr, self._hour = getattr(self, "_hour", None), None
        if hr is None:
            return []
        gt, presences = hr["gt"], hr["presences"]
        out = hr.get("out", [])
        pos = {p["npc"]: p for p in presences}
        for (a, b), ks in sorted(self.pending.items()):
            pl = (pos.get(a) or pos.get(b) or {}).get("place")
            sym = [k for k in ks if AP.EVENTS.get(k, {}).get("sym", True)]
            one = [(a, b, k) for k in ks if not AP.EVENTS.get(k, {}).get("sym", True)]
            self._meet(a, b, gt, sym, pl, one)
            out.append((a, b, "event", pl, ks))
        self.pending = {}
        self._plans_hour(presences, gt)
        self.counts["meetings"] += len(out)
        return out

    def base_kind(self, a, b, where):
        """Out in the yard or the street two people who aren't friends only stop to talk when one of them needs the
        company (lonely, or no friend at all); otherwise they wave and go on (Lua's wave in passing)."""
        if where in ("yard", "street") and self.graph.mutual(a, b) not in SG.GOOD:
            need = False
            for x in (a, b):
                st = (self.people.get(x) or {}).get("state") or {}
                need = need or bool(st.get("lonely") or st.get("friendless"))
            if not need:
                return "wave"
        return BASE_KIND.get(where, "talk")

    def note_states(self, presences):
        """What the graph says about each person's social life: friendless (nobody it calls a friend) or busy
        (BUSY_FRIENDS friends or more). The appraisal and the meeting step read them."""
        for p in presences:
            person = self.people.get(p["npc"])
            if person is None:
                continue
            g = self.graph
            n = sum(1 for o in g.known(p["npc"]) if g.status(p["npc"], o) in SG.GOOD)
            st = person.setdefault("state", {})
            st["friendless"] = n == 0
            st["busy"] = n >= BUSY_FRIENDS

    def _meet(self, a, b, gt, kinds, place, one=()):
        """kinds: symmetric things (talk, fought together...); one: [(doer, receiver, kind)] (saved, ran away...)."""
        g = self.graph
        before = g.mutual(a, b)
        self.ap.meet(a, b, gt, kinds or ["talk"], place=place)
        for d, r, k in one:
            self.ap.meet_event(d, r, gt, k, place)
        self.counts["appraisals"] += 1
        after = g.mutual(a, b)
        allk = list(kinds) + [k for _, _, k in one]
        if after != before:
            self.mutual_line(gt, a, b, before, after, allk, place)
        calm = not any(k in ("argued", "stole", "ran_away", "beat") for k in allk)
        # S3: grief changes choices: no asking out, no plans while one of them mourns
        calm = calm and not self.grieving(a) and not self.grieving(b)
        if calm and after in SG.GOOD:
            self.romance(a, b, gt)
        if calm:
            self.arrange(a, b, gt, place)

    def grieving(self, npc):
        return bool(((self.people.get(npc) or {}).get("state") or {}).get("grieving"))

    # ------------------------------------------------------------------ saving (S2, 12-14: a Brain restart keeps them)
    def _state_schema(self):
        self.graph.db.executescript("""
        CREATE TABLE IF NOT EXISTS social_plan (a TEXT NOT NULL, b TEXT NOT NULL, gt REAL NOT NULL, place TEXT,
            came TEXT, PRIMARY KEY (a, b));
        CREATE TABLE IF NOT EXISTS social_note (kind TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, gt REAL NOT NULL,
            PRIMARY KEY (kind, a, b));
        """)

    def save_state(self):
        """Arrangements, notes on doors, visits that found nobody home and the last fading day, in the graph's file
        (they lived in memory only in S1). One transaction; the tables are small (a few rows per NPC)."""
        db = self.graph.db
        self._state_schema()
        db.execute("DELETE FROM social_plan")
        db.executemany("INSERT INTO social_plan (a, b, gt, place, came) VALUES (?, ?, ?, ?, ?)",
                       [(k[0], k[1], p["gt"], p["place"], ",".join(sorted(p["came"])))
                        for k, p in sorted(self.plans.items())])
        db.execute("DELETE FROM social_note")
        rows = [("noted", k[0], k[1], v) for k, v in self.noted.items()]
        rows += [("note_by", w, "", v) for w, v in self.note_by.items()]
        rows += [("note_to", k[0], k[1], v) for k, v in self.note_to.items()]
        rows += [("missed", k[0], k[1], v) for k, v in self.missed.items()]
        rows += [("clash", k[0], k[1], v) for k, v in self.clashed.items()]
        # a group: one row, a = the group id, b = "lead|m1,m2,..." (6 members at most, so short)
        rows += [("group", gid, g["lead"] + "|" + ",".join(g["m"]), g["gt"]) for gid, g in self.groups.items()]
        if self.last_fade_day is not None:
            rows.append(("fade", "", "", float(self.last_fade_day)))
        db.executemany("INSERT OR REPLACE INTO social_note (kind, a, b, gt) VALUES (?, ?, ?, ?)", sorted(rows))
        db.commit()

    def load_state(self):
        self._state_schema()
        db = self.graph.db
        for a, b, gt, place, came in db.execute("SELECT a, b, gt, place, came FROM social_plan"):
            self.plans[(a, b)] = {"gt": gt, "place": place, "came": set(x for x in (came or "").split(",") if x)}
        for kind, a, b, gt in db.execute("SELECT kind, a, b, gt FROM social_note"):
            if kind == "noted":
                self.noted[(a, b)] = gt
            elif kind == "note_by":
                self.note_by[a] = gt
            elif kind == "note_to":
                self.note_to[(a, b)] = gt
            elif kind == "missed":
                self.missed[(a, b)] = gt
            elif kind == "clash":
                self.clashed[(a, b)] = gt
            elif kind == "group" and "|" in (b or ""):
                lead, ms = b.split("|", 1)
                self.groups[a] = {"lead": lead, "m": [x for x in ms.split(",") if x], "gt": gt}
            elif kind == "fade":
                self.last_fade_day = int(gt)

    # ------------------------------------------------------------------ "see you here in two days" (a small promise)
    def arrange(self, a, b, gt, place):
        """After a good talk two acquaintances (or friends) who liked it, one of them lonely, agree to meet at the same
        public place in ARRANGE_DAYS. Coming as they said builds trust; not coming for no reason costs some."""
        k = SG.pair_key(a, b)
        plan = self.plans.get(k)
        if plan is not None and plan["place"] == place and plan["gt"] <= gt < plan["gt"] + ARRANGE_WINDOW_H * 3600:
            del self.plans[k]
            self.ap.meet_event(a, b, gt, "kept_word", place)
            plan = None
        if plan is not None or not self.public(place):
            return
        ra, rb = self.graph.peek(a, b), self.graph.peek(b, a)
        if ra is None or rb is None or ra["liking"] < ARRANGE_LIKING or rb["liking"] < ARRANGE_LIKING:
            return
        lonely = [x for x in (a, b) if ((self.people.get(x) or {}).get("state") or {}).get("lonely")]
        if not lonely:
            return
        for x in (a, b):
            if sum(1 for kk in self.plans if x in kk) >= MAX_PLANS:
                return
        self.plans[k] = {"gt": gt + ARRANGE_DAYS * 86400, "place": place, "came": set()}

    def may_note(self, writer, reader, gt):
        """Leaving a note is a thing people do now and then, not at every closed door: at most one a week from the
        same writer and one in NOTE_PAIR_DAYS between the same two. Otherwise the visitor just tries another day."""
        row = self.graph.peek(writer, reader)
        if row is None or row["liking"] < NOTE_LIKING:
            return False
        last = self.note_by.get(writer)
        if last is not None and gt - last < NOTE_GAP_DAYS * 86400:
            return False
        last = self.note_to.get(SG.pair_key(writer, reader))
        return last is None or gt - last >= NOTE_PAIR_DAYS * 86400

    def note_left(self, writer, reader, gt, writer_home, text=None):
        """Nobody was home: the visitor leaves a note on the door asking them to come by tomorrow at the same hour.
        The writer waits at home then (plans_due gives it its own home), the reader comes over; a no-show for no
        reason is a small hurt, as with any arrangement."""
        k = SG.pair_key(writer, reader)
        self.note_by[writer] = gt
        self.note_to[k] = gt
        last = self.noted.get(k)
        if last is not None and gt - last < NOTE_STORY_DAYS * 86400:
            text = None                                    # the story says it once; the event still counts
        else:
            self.noted[k] = gt
        self.event_now("note", writer, reader, gt, text=text)
        if k not in self.plans:
            self.plans[k] = {"gt": gt + 86400, "place": writer_home, "came": set()}

    def plans_due(self, npc, gt, ahead_h=2):
        """Arrangements of this NPC starting within ahead_h hours (so it can set out in time): [(other, place, gt)]."""
        out = []
        for (a, b), p in sorted(self.plans.items()):
            if npc in (a, b) and gt <= p["gt"] + 3600 and p["gt"] - ahead_h * 3600 <= gt:
                out.append((b if npc == a else a, p["place"], p["gt"]))
        return out

    def _plans_hour(self, presences, gt):
        pos = {p["npc"]: p for p in presences}
        for k in sorted(self.plans):
            p = self.plans[k]
            if p["gt"] <= gt < p["gt"] + ARRANGE_WINDOW_H * 3600:
                for x in k:
                    if (pos.get(x) or {}).get("place") == p["place"]:
                        p["came"].add(x)
            elif gt >= p["gt"] + ARRANGE_WINDOW_H * 3600:
                del self.plans[k]
                came = p["came"]
                if len(came) == 1:
                    waited = next(iter(came))
                    other = k[1] if waited == k[0] else k[0]
                    op = pos.get(other)
                    excused = op is None or op.get("where") == "refuge" or not op.get("calm", True) or \
                        ((self.people.get(other) or {}).get("state") or {}).get("grieving")
                    if not excused:
                        self.ap.meet_event(other, waited, gt, "stood_up", p["place"])

    def _restatus_pair(self, a, b, gt, kinds, place):
        before = self.graph.mutual(a, b)
        for v, o in ((a, b), (b, a)):
            if self.graph.has(v, o):
                ch = AP.restatus(self.graph, v, o, gt, why="time")
                if ch is not None:
                    self.ap.changes.append((gt, v, o) + ch)
        after = self.graph.mutual(a, b)
        if after != before:
            self.mutual_line(gt, a, b, before, after, kinds, place)

    def romance(self, a, b, gt):
        for x in (a, b):
            # the game says this one isn't free (S2: dating a player, trapped, with a partner Lua knows)
            if (self.people.get(x) or {}).get("taken"):
                return None
        r = self.ap.maybe_ask(a, b, gt)
        if r is None:
            return None
        self.counts["asks"] += 1
        ans, asker, other = r
        pa, pb = self.people.get(asker), self.people.get(other)
        if ans == "yes":
            self.counts["yes"] += 1
            self.say(gt, asker, other, "together", "%s asked %s to be together. %s said yes."
                     % (first(pa), first(pb), she(pb).capitalize()))
        else:
            self.say(gt, asker, other, "turned_down", "%s asked %s to be together. %s said no, kindly."
                     % (first(pa), first(pb), she(pb).capitalize()))
        return r

    def event_now(self, kind, a, b, gt, place=None, text=None):
        """A one-off event outside a meeting (a theft found at home, a note on a door, a death blamed)."""
        before = self.graph.mutual(a, b)
        self.ap.meet_event(a, b, gt, kind, place)
        after = self.graph.mutual(a, b)
        if text:
            self.say(gt, a, b, kind, text)
        if after != before:
            self.mutual_line(gt, a, b, before, after, [kind], place)

    def break_ups(self, gt):
        n = 0
        done = set()
        for a in sorted(self.people):
            b = self.graph.partner_of(a)
            if b is None or SG.pair_key(a, b) in done:
                continue
            done.add(SG.pair_key(a, b))
            why = self.split_reason(a, b, gt)
            if self.ap.break_up_check(a, b, gt):
                n += 1
                self.say(gt, a, b, "broke_up", self.split_line(a, b, why))
        return n

    def split_reason(self, a, b, gt):
        """Why a couple is splitting (S3: a split has a reason both remember), from what went wrong between them in
        the last SPLIT_LOOK_DAYS. Call it before break_up_check (which adds its own row)."""
        kinds = [r[3] for r in self.graph.shared_between(a, b, since_gt=gt - SPLIT_LOOK_DAYS * 86400)]
        if "stole" in kinds:
            return "a theft"
        if "beat" in kinds:
            return "a beating"
        if "left_behind" in kinds or "ran_away" in kinds:
            return "one left the other in danger"
        if kinds.count("argued") >= 2:
            return "too many fights"
        if "stood_up" in kinds:
            return "one kept letting the other down"
        return "they grew apart"

    def split_line(self, a, b, why):
        return "%s and %s split up: %s." % (first(self.people.get(a)), first(self.people.get(b)), why)

    # ------------------------------------------------------------------ life choices (2B.4), all thresholds
    def missed_visit(self, visitor, host, gt):
        """The visitor found nobody home at this hour: it won't come at this time of day again for a while."""
        self.missed[(visitor, host)] = gt

    def missed_now(self, visitor, host, gt):
        """Did the visitor find nobody home at about this time of day lately? (what it learned of their routine)"""
        last = self.missed.get((visitor, host))
        if last is None or gt - last >= MISSED_DAYS * 86400:
            return False
        dh = abs(int(gt // 3600) % 24 - int(last // 3600) % 24)
        return min(dh, 24 - dh) <= MISSED_HOURS

    def visit_choice(self, npc, social, gt, reachable=None):
        """A lonely NPC (social < LONELY_SOCIAL) sets out to see the person it likes most whose home it knows.
        Someone it found out at this time of day lately is left for another hour (missed_visit, S2 item 4).
        Returns (who, (x, y)) or None (then it goes where people are: the caller's choice).
        S3: one who is grieving stays home (friends come to it: comfort_choice)."""
        if social >= LONELY_SOCIAL or self.grieving(npc):
            return None
        best = None
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            if row["status"] in SG.BAD or row["liking"] < VISIT_MIN_LIKING or not row["knows_home"]:
                continue
            if reachable is not None and not reachable(b):
                continue
            if self.missed_now(npc, b, gt):
                continue
            if SG.pair_key(npc, b) in self.plans:          # they already said when they'd see each other
                continue
            days = (gt - (row["last_gt"] or 0)) / 86400.0
            score = row["liking"] + row["familiarity"] / 2 + min(days, 7) * 3 + (20 if row["status"] == "partner"
                                                                                  else 0)
            key = (-score, b)
            if best is None or key < best[0]:
                best = (key, b, (row["home_x"], row["home_y"]))
        if best is None:
            return None
        return best[1], best[2]

    def seek_choice(self, npc, social, public, gt=None):
        """Lonely, with nobody whose home it knows: it goes back to where it last met someone it liked (the square,
        the trader's stop, a store), hoping to run into them again. public(place) -> True for a place anyone may go.
        Returns (who, place) or None. S3: not while grieving, and never to a place where it met an enemy lately."""
        if social >= LONELY_SOCIAL or self.grieving(npc):
            return None
        best = None
        avoid = self.avoid_places(npc, gt)
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            pl = row.get("last_place")
            if not pl or not public(pl) or row["status"] in SG.BAD or row["liking"] < SEEK_LIKING or pl in avoid:
                continue
            key = (-(row["liking"] + row["familiarity"] / 4), b)
            if best is None or key < best[0]:
                best = (key, b, pl)
        return (best[1], best[2]) if best else None

    def comfort_choice(self, npc, grieving):
        """Of the people grieving now, the one this NPC is fondest of (a friend or better, liking >= COMFORT_LIKING,
        home known). Returns the griever or None."""
        best = None
        for g_id in sorted(grieving):
            if g_id == npc:
                continue
            row = self.graph.peek(npc, g_id)
            if row is None or not row["knows_home"]:
                continue
            if self.graph.mutual(npc, g_id) not in SG.GOOD or row["liking"] < COMFORT_LIKING:
                continue
            if best is None or row["liking"] > best[0]:
                best = (row["liking"], g_id)
        return best[1] if best else None

    def move_in_choice(self, a, b, home_score, gt, home_parts=None):
        """Partners (or close friends) who live apart: after MOVE_IN_DAYS together, the one with the clearly worse
        home moves to the better one. home_score(npc) -> number (safety, food, barricades, people near).
        home_parts(npc) -> {"safety", "food", "people"} (optional, S3): the biggest gap is the reason told.
        Returns (mover, host, why) or None."""
        g = self.graph
        ra, rb = g.peek(a, b), g.peek(b, a)
        if ra is None or rb is None:
            return None
        if not (ra["status"] == rb["status"] == "partner"):
            return None
        since = ra["status_gt"] if ra["status_gt"] is not None else gt
        if gt - since < MOVE_IN_DAYS * 86400:
            return None
        if ra["liking"] < MOVE_IN_LIKING or rb["liking"] < MOVE_IN_LIKING:
            return None
        sa, sb = home_score(a), home_score(b)
        if abs(sa - sb) < MOVE_IN_BETTER:
            return None
        mover, host = (a, b) if sa < sb else (b, a)
        if home_parts is not None:
            pm, ph = home_parts(mover) or {}, home_parts(host) or {}
            gaps = sorted(((ph.get(k, 0) - pm.get(k, 0)), k) for k in MOVE_WHY)
            if gaps and gaps[-1][0] > 0:
                return mover, host, MOVE_WHY[gaps[-1][1]]
        return mover, host, "is the better home"

    def take_in_choice(self, npc, has_home):
        """Its home was overrun: who it goes to (a partner, kin, then the fondest friend; home known).
        has_home(who) -> bool. Returns who or None."""
        best = None
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            if not row["knows_home"] or not has_home(b):
                continue
            back = self.graph.peek(b, npc)
            if back is None or back["liking"] < LOST_HOME_LIKING or row["liking"] < LOST_HOME_LIKING:
                continue
            rank = 0 if row["status"] == "partner" else 1 if row["kin"] else 2
            key = (rank, -row["liking"], b)
            if best is None or key < best:
                best = key
        return best[2] if best else None

    def theft_choice(self, npc, hungry_days, has_food_out):
        """Starving (hungry_days >= THEFT_HUNGRY_DAYS) and greedy or unkind enough: it takes food from someone it
        dislikes, or a stranger whose home it knows, while they are out. has_food_out(who) -> True when that home has
        food and nobody is in. Returns the victim or None. Kind NPCs go hungry instead."""
        p = self.people.get(npc) or {}
        if hungry_days < THEFT_HUNGRY_DAYS:
            return None
        if AP.trait(p, "greed") < THEFT_GREED and AP.trait(p, "kindness") > THEFT_UNKIND:
            return None
        best = None
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            if not row["knows_home"] or row["kin"] or row["status"] in SG.GOOD or row["liking"] > 10:
                continue
            if not has_food_out(b):
                continue
            key = (row["liking"], b)
            if best is None or key < best:
                best = key
        return best[1] if best else None

    # ------------------------------------------------------------------ S3 (12-14): feuds, groups, homes they know
    def avoid_places(self, npc, gt=None):
        """Places where it met an enemy in the last FEUD_AVOID_DAYS: it keeps away from them (a feud, 2B.4).
        gt None = any time. Returns a set of place keys."""
        out = set()
        g = self.graph
        for b in g.known(npc):
            row = g.peek(npc, b)
            if row["status"] != "enemy" or not row.get("last_place"):
                continue
            if gt is not None and row["last_gt"] is not None and gt - row["last_gt"] > FEUD_AVOID_DAYS * 86400:
                continue
            out.add(row["last_place"])
        return out

    def clash_choice(self, a, b, gt, contested, fight_score):
        """Two enemies cross at a contested place (the same store or houses while food is short, or one's grudge
        target in reach): the one holding the grudge (a grave wrong: a theft, a beating) who is brave enough and not
        afraid of the other starts a fight (C3 and feuds, 2B.4; never a coin). fight_score(npc) -> a number (hp,
        weapon, skill, bravery, friends beside it). The higher score wins; an exact tie goes by social_graph.tiebreak.
        At most once in CLASH_GAP_DAYS between the same two. Returns (winner, loser, starter) or None; the caller
        plays the hurt (death only by real wounds) and calls clash_done."""
        if not contested or self.graph.mutual(a, b) != "enemy":
            return None
        k = SG.pair_key(a, b)
        last = self.clashed.get(k)
        if last is not None and gt - last < CLASH_GAP_DAYS * 86400:
            return None
        best = None
        for v, o in ((a, b), (b, a)):
            row = self.graph.peek(v, o)
            pv = self.people.get(v) or {}
            if row is None or (row.get("wrongs") or 0) < 1 or (row.get("fear") or 0) >= CLASH_FEAR:
                continue
            if AP.trait(pv, "bravery") < CLASH_BRAVERY or self.grieving(v):
                continue
            key = (row["liking"], -AP.trait(pv, "bravery"), v)      # the angriest, then the bravest, starts it
            if best is None or key < best[0]:
                best = (key, v)
        if best is None:
            return None
        starter = best[1]
        sa, sb = fight_score(a), fight_score(b)
        if sa == sb:
            win = a if SG.tiebreak(k[0], k[1], int(gt // 3600)) < 0.5 else b
        else:
            win = a if sa > sb else b
        return win, (b if win == a else a), starter

    def clash_done(self, win, lose, starter, gt, place=None, hurt=None):
        """What a fight leaves: the loser was beaten (it fears the winner now, which keeps it from starting the next
        one for a while), the story line. hurt = the wound's words, when the caller knows them."""
        self.clashed[SG.pair_key(win, lose)] = gt
        other = lose if starter == win else win
        before = self.graph.mutual(win, lose)
        self.ap.meet_event(win, lose, gt, "beat", place)
        W, L = first(self.people.get(win)), first(self.people.get(lose))
        S, O = first(self.people.get(starter)), first(self.people.get(other))
        how = (" %s got %s." % (L, hurt)) if hurt else " %s came off worse." % L
        self.say(gt, starter, other, "clash", "%s went for %s%s.%s" % (S, O, self.at(place), how))
        after = self.graph.mutual(win, lose)
        if after != before:
            self.mutual_line(gt, win, lose, before, after, ["beat"], place)

    def group_hour(self, gt, home_of, alive=None):
        """Friends who look out for each other (2B.4 "form a household or group"): GROUP_MIN+ mutual friends whose
        homes are within GROUP_TILES of each other, who went through something together lately (a fight, a horde, a
        shortage: GROUP_HARD_KINDS in GROUP_HARD_DAYS), and one of them leads (sociability + bravery >= GROUP_LEAD).
        A group breaks when a member dies, moves far, or two of them fall out. home_of(npc) -> (x, y) or None.
        Returns (formed, ended): [(gid, members, lead)], [(gid, members, why)]. Once a game day is plenty."""
        g = self.graph
        alive = set(alive) if alive is not None else set(self.people)
        formed, ended = [], []
        in_group = {}
        for gid in sorted(self.groups):
            grp = self.groups[gid]
            ms = grp["m"]
            why = None
            for m in ms:
                if m not in alive:
                    why = "%s is gone" % first(self.people.get(m))
                    break
            if why is None:
                for i in range(len(ms)):
                    for j in range(i + 1, len(ms)):
                        if why is None and g.mutual(ms[i], ms[j]) not in SG.GOOD:
                            why = "%s and %s fell out" % (first(self.people.get(ms[i])), first(self.people.get(ms[j])))
            if why is None and not self._near_all(ms, home_of):
                why = "they live too far apart now"
            if why is not None:
                del self.groups[gid]
                ended.append((gid, list(ms), why))
                self.say(gt, ms[0], ms[1] if len(ms) > 1 else None, "group_end",
                         "%s don't stick together any more: %s." % (self.names(ms), why))
                continue
            for m in ms:
                in_group[m] = gid
        for a in sorted(alive):
            if a in in_group or a not in self.people or home_of(a) is None:
                continue
            # its friends, cheaply: its own row says friend or better, then theirs (= mutual in SG.GOOD), best first
            fr = [b for b in g.known(a) if g.rows[(a, b)]["status"] in SG.GOOD and g.status(b, a) in SG.GOOD]
            if len(fr) < GROUP_MIN - 1:
                continue
            fr.sort(key=lambda b: (-g.rows[(a, b)]["liking"], b))
            ms = [a]
            for b in fr:
                if b in in_group or b in ms or b not in alive or home_of(b) is None:
                    continue
                if all(g.mutual(b, m) in SG.GOOD for m in ms) and self._near_all(ms + [b], home_of):
                    ms.append(b)
                    if len(ms) >= GROUP_MAX:
                        break
            if len(ms) < GROUP_MIN or not self._hard_times(ms, gt):
                continue
            lead = max(ms, key=lambda m: (AP.trait(self.people.get(m) or {}, "sociability") +
                                          AP.trait(self.people.get(m) or {}, "bravery"), m))
            pl = self.people.get(lead) or {}
            if AP.trait(pl, "sociability") + AP.trait(pl, "bravery") < GROUP_LEAD:
                continue
            ms = sorted(ms)
            gid = "g:" + lead + ":" + str(int(gt // 86400))
            self.groups[gid] = {"m": ms, "lead": lead, "gt": gt}
            for m in ms:
                in_group[m] = gid
            formed.append((gid, ms, lead))
            self.say(gt, lead, [m for m in ms if m != lead][0], "group",
                     "%s look out for each other now. %s keeps them together." % (self.names(ms), first(pl)))
        return formed, ended

    def names(self, ms):
        fs = [first(self.people.get(m)) for m in ms]
        return fs[0] if len(fs) == 1 else ", ".join(fs[:-1]) + " and " + fs[-1]

    def _near_all(self, ms, home_of):
        hs = [home_of(m) for m in ms]
        if any(h is None for h in hs):
            return False
        r2 = GROUP_TILES * GROUP_TILES
        return all((hs[i][0] - hs[j][0]) ** 2 + (hs[i][1] - hs[j][1]) ** 2 <= r2
                   for i in range(len(hs)) for j in range(i + 1, len(hs)))

    def _hard_times(self, ms, gt):
        """They went through something together lately: a hard shared event between two of them, or one of them
        hungry now (a shortage they face together)."""
        since = gt - GROUP_HARD_DAYS * 86400
        for i in range(len(ms)):
            if ((self.people.get(ms[i]) or {}).get("state") or {}).get("hungry"):
                return True
            for j in range(i + 1, len(ms)):
                if self.graph.shared_between(ms[i], ms[j], since_gt=since, kinds=GROUP_HARD_KINDS):
                    return True
        return False

    def group_of(self, npc):
        for gid in sorted(self.groups):
            if npc in self.groups[gid]["m"]:
                return gid
        return None

    def home_known(self, npc, home):
        """Its home became known after the rows were seeded (S2 next step 6): kin, partners and people who knew where
        it lived before (a neighbours tie, or liking 40+ from the start) know it now too. Returns rows filled."""
        if home is None:
            return 0
        n = 0
        g = self.graph
        for v in g.known(npc):                       # the ties that matter run both ways (kin, partners, cast ties)
            row = g.peek(v, npc)
            o = npc
            if row is None or (row["knows_home"] and (row["home_x"], row["home_y"]) == (home[0], home[1])):
                continue
            start = AP.TIE_START.get(row.get("tie") or "") or {}
            if row.get("kin") or start.get("_home") or row["status"] == "partner" or \
                    (row.get("tie") and row["liking"] >= 40):
                g.set(v, o, knows_home=1, home_x=home[0], home_y=home[1])
                n += 1
        return n
