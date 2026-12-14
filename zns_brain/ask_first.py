"""Lane L8: NPCs ask a player first before a big life change (12-15, docs/LANE_L8_2026-12-15.md).

Living World S3 (social_life.py) left two hooks: ask_first(kind, a, b, why, gt) before a move-in and
hold_split(a, b, why, gt) before a split. This fills them. The Brain doesn't know the players, so Lua does the asking
(server/ZNS/ZNS_AskFirst.lua: a friend who is online, a walk-up or a letter, the answer in the talk window); the Brain
only waits for Lua's word, so a change a player talks an NPC out of never reaches the story log.

Only while the social hour's last line says "af": true (Lua's sandbox askFirst on at this release stage and its live
flag askFirst on, S3 running). Otherwise every hook says "go", as before.

Out (bridge call "social" to the NPC a, ZNS_SocialLife SL.fromEngine -> AF.fromBrain):
    {"k": "ask", "c": "movein" | "split", "o": b, "w": why}     ask a player first (no "w" when there is no reason:
                                                                 never an empty string on the wire)
In (the deeds of the next social line, viewer = a, doer = b; ZNS_AskFirstData AFD.REPLY):
    askGoMove / askGoSplit       go ahead (a player said yes or "your call", nobody was there to ask, or no answer
                                 in a game day): a move-in is proposed again the next hour, a split goes through the
                                 next time the couple is below the line
    askHoldMove / askHoldSplit   a player is being asked: hold for HOLD_H
    askNoMove / askNoSplit       a player said no: not for social_life.ASK_REFUSED_DAYS; a couple told to give it
                                 another try like each other a little more (SPLIT_NO_LIKING)
    askWaitMove / askWaitSplit   a player said wait: asked again at the next daily look (LIFE_HOUR)
No answer from Lua in REPLY_H (an old mod, the line lost): the Brain asks again then.
No dice; memory only (a restart asks again, and Lua keeps the answers it has).
"""

from . import protocol

REPLY_H = 3                   # Lua's word comes on the next social line; asked again after this long without one
HOLD_H = 22                   # a player is being asked: = Lua's AFD.ANSWER_H (20) + 2
GO_KEEP_H = 6                 # a "go" waits this long to be used
LOOK_HOUR = 19                # = social_life.LIFE_HOUR (Lua's AFD.LOOK_HOUR)
LOOK_MIN_H = 12               # "wait": the next daily look at least this far away (= Lua's AF.nextLook)
SPLIT_NO_LIKING = 4.0         # "give it another try": liking both ways
KEEP_MAX = 400                # keys kept at most (the oldest go)

REPLIES = {
    "askGoMove": ("go", "movein"), "askGoSplit": ("go", "split"),
    "askHoldMove": ("hold", "movein"), "askHoldSplit": ("hold", "split"),
    "askNoMove": ("no", "movein"), "askNoSplit": ("no", "split"),
    "askWaitMove": ("wait", "movein"), "askWaitSplit": ("wait", "split"),
}


def key(kind, a, b):
    if kind == "split" and b < a:
        a, b = b, a
    return (kind, a, b)


def next_look(gt):
    t = (int(gt) // 86400) * 86400 + LOOK_HOUR * 3600
    while t - gt < LOOK_MIN_H * 3600:
        t += 86400
    return t


class AskFirst:
    """The L8 hooks of one SocialLife (sl): sl.af says whether Lua asks players now."""

    def __init__(self, sl):
        self.sl = sl
        self.hold = {}          # key -> gt until which the change waits (asked / a player is being asked / wait)
        self.go = {}            # key -> (a, b, why, gt): Lua said go
        self.no = {}            # split key -> gt until which a split waits (a player said no)
        self.why = {}           # key -> the reason we asked with
        self.calls = []         # (npc, args) waiting for the Brain's next send
        self.out = {"asked": 0, "go": 0, "hold": 0, "no": 0, "wait": 0, "reasked": 0, "nudged": 0}

    def on(self):
        return getattr(self.sl, "af", False) is True

    # ------------------------------------------------------------------ the hooks
    def ask_first(self, kind, a, b, why, gt):
        """social_life._big: "go" | "wait" | "no" (the Brain's refused dict holds a no)."""
        if not self.on():
            return "go"
        k = key(kind, a, b)
        g = self.go.pop(k, None)
        if g is not None and gt - g[3] <= GO_KEEP_H * 3600:
            return "go"
        if kind == "split" and self.no.get(k, -1) > gt:
            return "no"
        if self.hold.get(k, -1) > gt:
            return "wait"
        args = {"k": "ask", "c": kind, "o": b}
        if protocol.is_str(why, protocol.MAX_ID):
            args["w"] = why
        self.calls.append((a, args))
        if k in self.why:
            self.out["reasked"] += 1
        self.why[k] = why
        self.hold[k] = gt + REPLY_H * 3600
        self.out["asked"] += 1
        self._trim()
        return "wait"

    def hold_split(self, a, b, why, gt):
        """social_life._couples: True = not yet."""
        return self.ask_first("split", a, b, why, gt) != "go"

    def take_calls(self):
        out, self.calls = self.calls, []
        return out

    def ready_moves(self, gt):
        """Move-ins Lua said go to, to propose again now: [(a, b, why)] (the go stays until ask_first uses it)."""
        out = []
        for k in sorted(self.go):
            a, b, why, at = self.go[k]
            if k[0] != "movein":
                continue
            if gt - at > GO_KEEP_H * 3600:
                del self.go[k]
                continue
            out.append((a, b, why or "is the better home"))
        return out

    # ------------------------------------------------------------------ Lua's word
    def on_deed(self, viewer, doer, deed, gt):
        """A deed of the social line. True when it was Lua's word about an ask (then it is not an appraisal event)."""
        m = REPLIES.get(deed)
        if m is None:
            return False
        verdict, kind = m
        k = key(kind, viewer, doer)
        why = self.why.get(k)
        if verdict == "go":
            self.hold.pop(k, None)
            self.no.pop(k, None)
            self.go[k] = (viewer, doer, why, gt)
        elif verdict == "hold":
            self.hold[k] = gt + HOLD_H * 3600
        elif verdict == "wait":
            self.hold[k] = next_look(gt)
        elif verdict == "no":
            self.hold.pop(k, None)
            self.go.pop(k, None)
            if kind == "movein":
                self.sl.refused[(kind, viewer, doer)] = gt
            else:
                self.no[k] = gt + _refused_days() * 86400
                self._nudge(viewer, doer, gt)
        self.out[verdict] += 1
        self._trim()
        return True

    def _nudge(self, a, b, gt):
        """A friend told the couple to give it another try: they like each other a little more."""
        g = getattr(self.sl, "graph", None)
        if g is None or g.peek(a, b) is None or g.peek(b, a) is None:
            return
        for v, o in ((a, b), (b, a)):
            r = g.get(v, o, gt)
            r["liking"] = min(100.0, float(r["liking"]) + SPLIT_NO_LIKING)
            g.touch(v, o)
        self.out["nudged"] += 1

    def forget(self, npc):
        for d in (self.hold, self.go, self.no, self.why):
            for k in [k for k in d if npc in (k[1], k[2])]:
                del d[k]

    def _trim(self):
        for d in (self.hold, self.go, self.no, self.why):
            if len(d) > KEEP_MAX:
                for k in sorted(d)[:len(d) - KEEP_MAX]:
                    del d[k]


def _refused_days():
    from . import social_life
    return social_life.ASK_REFUSED_DAYS
