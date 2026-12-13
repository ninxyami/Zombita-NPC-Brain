"""NPC to NPC life, hour by hour (Living World S1, 12-12; LIVING_WORLD_V2 Part 2B.2-2B.4 and 2B.6).

TownLife ties the pieces together for the Brain (and for the offline town sim, python/engine_bench/town_sim.py):
- meetings.Opportunities: who crossed whom this hour (real co-location, never a coin), in budgeted slices;
- appraisal.Appraiser: what the meeting and what happened in it did to both of them (thresholds, never coins);
- the life choices that come from those numbers (2B.4), as plain answers the caller acts on: who a lonely NPC visits,
  who comforts a griever, who moves in with whom and why, who a starving, greedy NPC robs;
- a story line for every status change and big moment (social_graph.story).

S1 is the Brain and the offline harness only: nothing here is wired to the game yet. S2 feeds on-screen meetings and
Lua's events into the same appraisal and sends `rel` changes; S3 turns the choices into real trips and moves.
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
COMFORT_LIKING = 25           # a friend at least this fond goes to sit with a griever
MOVE_IN_DAYS = 5              # partners this long together before one moves in
MOVE_IN_LIKING = 60
MOVE_IN_BETTER = 8            # one home must score this much better (safer, fuller, nearer their people)
LOST_HOME_LIKING = 30         # who takes in someone whose home was overrun: kin, a partner or a friend this fond
THEFT_GREED = 60              # a starving NPC this greedy (or this unkind) takes food from someone it dislikes
THEFT_UNKIND = 35
THEFT_HUNGRY_DAYS = 1.0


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
        [(a, b, where, place, kinds)]. Shared events added with add_event are appraised with their pair's meeting."""
        g = self.graph
        day = int(gt // 86400)
        if self.last_fade_day is None:
            self.last_fade_day = day
        elif day > self.last_fade_day:
            for d in range(self.last_fade_day + 1, day + 1):
                g.fade_day(d * 86400.0, lambda n: (self.people.get(n) or {}).get("ptype"))
                seen = set()
                for a in sorted(self.people):
                    for b in g.known(a):
                        k = SG.pair_key(a, b)
                        if k not in seen:
                            seen.add(k)
                            self._restatus_pair(k[0], k[1], d * 86400.0, ["time"], None)
            self.last_fade_day = day
        self.note_states(presences)
        self.op.start(presences, gt)
        met = self.op.run(budget)
        out = []
        pairs_done = set()
        pos = {p["npc"]: p for p in presences}
        for a, b, where, place in met:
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
                    if AP.EVENTS.get(kind, {}).get("sym", True):
                        kinds.append(kind)
                    else:
                        one.append((d, r, kind))
            self._meet(a, b, gt, kinds, place, one)
            pairs_done.add(SG.pair_key(a, b))
            out.append((a, b, where, place, kinds + [k for _, _, k in one]))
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
        if calm and after in SG.GOOD:
            self.romance(a, b, gt)
        if calm:
            self.arrange(a, b, gt, place)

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
            if self.ap.break_up_check(a, b, gt):
                n += 1
                self.say(gt, a, b, "broke_up", "%s and %s split up." % (first(self.people.get(a)),
                                                                      first(self.people.get(b))))
        return n

    # ------------------------------------------------------------------ life choices (2B.4), all thresholds
    def visit_choice(self, npc, social, gt, reachable=None):
        """A lonely NPC (social < LONELY_SOCIAL) sets out to see the person it likes most whose home it knows.
        Returns (who, (x, y)) or None (then it goes where people are: the caller's choice)."""
        if social >= LONELY_SOCIAL:
            return None
        best = None
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            if row["status"] in SG.BAD or row["liking"] < VISIT_MIN_LIKING or not row["knows_home"]:
                continue
            if reachable is not None and not reachable(b):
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

    def seek_choice(self, npc, social, public):
        """Lonely, with nobody whose home it knows: it goes back to where it last met someone it liked (the square,
        the trader's stop, a store), hoping to run into them again. public(place) -> True for a place anyone may go.
        Returns (who, place) or None."""
        if social >= LONELY_SOCIAL:
            return None
        best = None
        for b in self.graph.known(npc):
            row = self.graph.peek(npc, b)
            pl = row.get("last_place")
            if not pl or not public(pl) or row["status"] in SG.BAD or row["liking"] < SEEK_LIKING:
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

    def move_in_choice(self, a, b, home_score, gt):
        """Partners (or close friends) who live apart: after MOVE_IN_DAYS together, the one with the clearly worse
        home moves to the better one. home_score(npc) -> number (safety, food, barricades, people near).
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
        return mover, host, "the better home"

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
