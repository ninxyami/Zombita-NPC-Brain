"""Brain layer 6, the relationship half: history on top of Lua's deeds.

Lua already moves trust / liking / fear / debt for every deed (ZNS_Talk.deed, the one door, with the floater the
player sees). Python does NOT repeat those numbers. It adds what only a long memory can know:

- first impressions: the first good or bad thing someone did sticks (one extra liking nudge, once)
- grudges: hurt twice within two game days and it turns into a grudge; trust drops more each time, kindness is met
  with suspicion for a while, and the grudge fades (halves every 3 game days, see MemoryStore.forget)
- gratitude: big help (treated wounds, saved a life) builds gratitude: extra debt and trust, and a memory line
- a streak of kindness (3 good things in 3 days, nothing bad) warms them up a little more

Every nudge goes out as a `rel` line; Python's own nudges per person are capped per game day (DAILY_CAP) so the two
brains can't run a relationship away. Facts worth keeping go back to Lua's memory ring as `fact` lines.
"""

from . import bonds
from . import memory as M

DAILY_CAP = 15          # sum of |delta| Python adds per NPC + person per game day
GRUDGE_WINDOW_H = 48
STREAK_WINDOW_H = 72
GRATEFUL_AT = 0.9       # gratitude this high = "I owe them" (one life saved is enough)


def _cap(p, day, want):
    """How much of `want` still fits under today's cap (sign kept)."""
    if p.get("nudge_day") != day:
        p["nudge_day"] = day
        p["nudge_used"] = 0
    room = DAILY_CAP - (p.get("nudge_used") or 0)
    if room <= 0:
        return 0
    take = max(-room, min(room, want))
    p["nudge_used"] = (p.get("nudge_used") or 0) + abs(take)
    return take


def sign_of(kind, who, text):
    """(+1/0/-1, weight) of an event from a person."""
    if kind == "deed":
        return M.deed_value(text)
    if kind == "hurt":
        return (-1, 0.6)
    if kind in ("saved", "helped"):
        return (1, 0.8)
    if kind == "talk":
        return (0, 0.1)
    return (0, 0.0)


def on_event(mem, npc, gt, kind, who, text):
    """Update the person row for one stored event. Returns (rels, facts):
    rels = [(who, field, delta, why)], facts = [{"kind", "text", "who"}]."""
    rels, facts = [], []
    if not M.is_person(who) or who == npc:
        return rels, facts
    p = mem.person(npc, who)
    if p["first_gt"] is None:
        p["first_gt"] = gt
    p["last_gt"] = gt
    sign, weight = sign_of(kind, who, text)
    if kind == "talk" or (kind == "deed" and text == "talk"):
        p["talks"] = (p["talks"] or 0) + 1
    if kind == "deed" and isinstance(text, str) and text.startswith("gift"):
        p["gifts"] = (p["gifts"] or 0) + 1
    day = int(gt // 86400)
    name = who

    def nudge(field, delta, why):
        d = _cap(p, day, delta)
        if d:
            rels.append((who, field, d, why))

    if sign > 0:
        p["good"] = (p["good"] or 0) + 1
    elif sign < 0:
        p["bad"] = (p["bad"] or 0) + 1

    # first impression: the first deed that meant something, once
    if sign != 0 and not p["impression_sent"] and weight >= 0.3:
        p["first_sign"] = sign
        p["impression_sent"] = 1
        nudge("liking", sign * (3 + round(3 * weight)), "first impression")
        facts.append({"kind": "impression", "who": who,
                      "text": ("First time I met %s they were kind to me" if sign > 0
                               else "First time I met %s they did me wrong") % name})

    if sign < 0:
        since = gt - GRUDGE_WINDOW_H * 3600
        bad = [r for r in mem.events(npc, since_gt=since, who=who, limit=50) if sign_of(r["kind"], who, r["text"])[0] < 0]
        if len(bad) >= 2:
            before = p["grudge"] or 0
            p["grudge"] = before + weight
            p["mood_gt"] = gt
            nudge("trust", -int(2 + 2 * min(3, p["grudge"])), "grudge")
            nudge("liking", -2, "grudge")
            if before < 1 <= p["grudge"]:
                facts.append({"kind": "grudge", "who": who, "text": "I don't trust %s. They keep hurting me" % name})
    elif sign > 0:
        if (p["grudge"] or 0) >= 1:
            # kindness from someone they hold a grudge against: noticed, but trusted less than it would be
            nudge("trust", -2, "still wary")
            p["grudge"] = max(0.0, p["grudge"] - weight * 0.5)
            p["mood_gt"] = gt
        if weight >= 0.6:
            before = p["gratitude"] or 0
            p["gratitude"] = before + weight
            p["mood_gt"] = gt
            nudge("debt", 3, "gratitude")
            if weight >= 0.9:
                nudge("trust", 3, "gratitude")
            if before < GRATEFUL_AT <= p["gratitude"]:
                facts.append({"kind": "grateful", "who": who, "text": "I owe %s. They were there when it mattered" % name})
        since = gt - STREAK_WINDOW_H * 3600
        recent = mem.events(npc, since_gt=since, who=who, limit=50)
        signs = [sign_of(r["kind"], who, r["text"])[0] for r in recent]
        if signs.count(1) >= 3 and -1 not in signs and mem.fact_due(npc, "streak:" + who, gt, gap_h=72):
            nudge("liking", 2, "kept being kind")
    mem.save_person(p)
    return rels, facts


def on_chat_tone(mem, npc, gt, who, tone):
    """Free talk: Lua turns the tone into a word-capped deed (chatWarm / chatRude) itself; Python only counts it."""
    if not M.is_person(who):
        return
    p = mem.person(npc, who)
    if p["first_gt"] is None:
        p["first_gt"] = gt
    p["last_gt"] = gt
    p["chats"] = (p["chats"] or 0) + 1
    if tone == "rude":
        p["bad"] = (p["bad"] or 0) + 1
    mem.save_person(p)


def band(rel, enemy=True):
    """Same bands as ZNS_Talk.band: friend / known / stranger / disliked. Since lane L3 (12-12) one rule for players and
    NPCs, ZNS_BondData BD.band (bonds.band): a best friend is a friend here, an enemy (enemyBand) disliked."""
    if not rel:
        return "stranger"
    return bonds.TALK_BAND[bonds.band(rel, enemy=enemy)]


def band_full(rel, partner=False, enemy=True):
    """BD.band's own word: partner / enemy / disliked / bestFriend / close / friend / known / stranger."""
    return bonds.band(rel, partner=partner, enemy=enemy)


# ------------------------------------------------------------------ loyalty from real feelings (beyond-idea 5, 11-27)
# docs/LOYALTY_2026-11-27.md. The mirror of shared/ZNS/ZNS_LoyaltyData.lua (LY): the same weights, bands and reasons,
# so on the facts Lua sends the engine answers exactly as Lua would (python/tests/test_loyalty.py runs both on the
# same facts through lupa). Change both together. What only the engine knows goes on top of those facts:
#   - grudges and gratitude it remembers (the people rows above, fading on their own clock) when Lua's named feeling
#     has run out
#   - the promises in its store (mind.py promises, mine = 0: "wait", "guard", "home"), kept or broken, fading
#   - what it saw and heard of the person (mind.py evidence: witnessed deeds, rumours; not the promise rows)
# Lua asks with a "loyalty" event (npc = the companion, who = its leader, text "ask:wait trust=31 ... m=<mates>") and
# tells it "promise:<kind> h=<hours>", "kept:<kind>", "broken:<kind>", "left:road", "drop:wait"; groups ask with
# "ask:fac" / "ask:facp" (npc = the group, community.faction_target). Answers go back as the bridge call "loyalty":
# {k = "wait", who, v (score for a plain wait), why, s (sign)}, {k = "clash", b, v, why}, {k = "fac", b, v}.

import logging as _logging
import math as _math

log = _logging.getLogger("zns_brain.relations")

LOYAL_BASE = 50
LOYAL_W = {
    "trust": 0.3, "liking": 0.2, "fear": -0.6, "debt": 0.15, "patience": 0.15,
    "kept": 5, "broken": -16, "left": -7,
    "grateful": 10, "lifeTrust": 14, "owesYou": 6,
    "hurt": -8, "resents": -15, "betrayed": -25,
    "heard": 15,
}
LOYAL_ORDER = ("broken", "left", "betrayed", "resents", "hurt", "fear", "trust", "liking", "heard", "lifeTrust",
               "grateful", "kept", "owesYou", "debt", "patience")
LOYAL_KEPT_MAX = 4
LOYAL_HALF_DAYS = 7
LOYAL_GLAD, LOYAL_OK, LOYAL_SHORT = 75, 40, 22
LOYAL_WHY_MIN = 3
LOYAL_STORY_MIN = 8
LOYAL_REASON = {
    "broken": "broken", "left": "left", "betrayed": "grudge", "resents": "grudge", "hurt": "grudge", "fear": "fear",
    "trust": "trust", "liking": "liking", "heard": "heard", "lifeTrust": "life", "grateful": "grateful",
    "kept": "kept", "owesYou": "owes", "debt": "owes", "patience": "patience", "brave": "brave",
}
LOYAL_OK_STORY = ("broken", "left", "lifeTrust", "grateful", "kept", "betrayed", "resents", "heard")
LOYAL_FACTS = ("trust", "liking", "fear", "debt", "patience", "bravery", "kept", "broken", "left", "grateful",
               "lifeTrust", "owesYou", "hurt", "resents", "betrayed")
LOYAL_KINDS = ("wait", "guard", "home")
CLASH_LIKING = -20       # = LY.CLASH_LIKING
CLASH_TRUST = -25
# what only the engine adds
ENGINE_GRUDGE_AT = 1.0   # a remembered grudge this strong counts as "resents" (and a companion clash)
HEARD_MIN_SURE = 0.3     # its evidence about someone counts once it is this sure
HEARD_DISTRUST = -0.5    # what it heard of a fellow companion this bad: it won't travel with them
HEARD_SKIP = ("broke a promise", "kept a promise")     # those are promises, counted as such, not as hearsay
PROMISE_EVIDENCE = {"kept": 3, "broken": -6}           # what a kept / broken wait does to its opinion (mind.py)


def _n(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and _math.isfinite(v) else 0


def loyal_fade(v, at_h, now_h):
    """LY.fade: half after LOYAL_HALF_DAYS game days."""
    v = _n(v)
    if v <= 0:
        return 0
    dh = _n(now_h) - _n(at_h)
    if dh <= 0:
        return v
    return v * 0.5 ** (dh / 24 / LOYAL_HALF_DAYS)


def loyal_parts(f):
    """LY.parts for a plain wait (Lua adds the kind of order and a guard's bravery itself)."""
    W = LOYAL_W
    return {
        "trust": W["trust"] * _n(f.get("trust")), "liking": W["liking"] * _n(f.get("liking")),
        "fear": W["fear"] * _n(f.get("fear")), "debt": W["debt"] * _n(f.get("debt")),
        "patience": W["patience"] * (_n(f.get("patience", 50)) - 50),
        "kept": W["kept"] * min(LOYAL_KEPT_MAX, max(0, _n(f.get("kept")))),
        "broken": W["broken"] * max(0, _n(f.get("broken"))), "left": W["left"] * max(0, _n(f.get("left"))),
        "grateful": W["grateful"] * _n(f.get("grateful")), "lifeTrust": W["lifeTrust"] * _n(f.get("lifeTrust")),
        "owesYou": W["owesYou"] * _n(f.get("owesYou")), "hurt": W["hurt"] * _n(f.get("hurt")),
        "resents": W["resents"] * _n(f.get("resents")), "betrayed": W["betrayed"] * _n(f.get("betrayed")),
        "heard": W["heard"] * max(-1, min(1, _n(f.get("heard")))),
    }


def loyal_score(f):
    parts = loyal_parts(f)
    s = LOYAL_BASE
    for k in LOYAL_ORDER:
        s += parts.get(k) or 0
    return max(0, min(100, s)), parts


def loyal_band(score):
    if score >= LOYAL_GLAD:
        return "glad"
    if score >= LOYAL_OK:
        return "ok"
    if score >= LOYAL_SHORT:
        return "short"
    return "no"


def loyal_why(parts, band):
    """LY.why: (reason, sign) of the strongest part in the direction of the answer, or (None, 0)."""
    best, bv = None, 0
    for k in LOYAL_ORDER + ("brave",):
        v = parts.get(k) or 0
        if band in ("no", "short"):
            fits = v < 0
        elif band == "glad":
            fits = v > 0 and k not in ("patience", "liking", "debt")
        else:
            fits = k in LOYAL_OK_STORY
        if k == "debt" and v < 0:
            fits = False
        need = LOYAL_STORY_MIN if band == "ok" else LOYAL_WHY_MIN
        if fits and abs(v) >= need and abs(v) > abs(bv):
            best, bv = k, v
    if best is None:
        return None, 0
    return LOYAL_REASON[best], (-1 if bv < 0 else 1)


def loyal_answer(f):
    """(score, band, why, sign) for a plain wait: LY.answer(f, "wait")."""
    score, parts = loyal_score(f)
    band = loyal_band(score)
    why, sign = loyal_why(parts, band)
    return score, band, why, sign


def ask_facts(text):
    """'ask:wait trust=31 kept=2 m=ZNS_3,ZNS_7' -> (facts, mates) or None."""
    parts = str(text or "").split()
    if not parts or parts[0] != "ask:wait":
        return None
    f, mates = {}, []
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        if k == "m":
            mates = [m for m in v.split(",") if m][:8]
        elif k in LOYAL_FACTS:
            try:
                num = float(v)
            except ValueError:
                continue
            if _math.isfinite(num):
                f[k] = num
    f.setdefault("patience", 50)
    f.setdefault("bravery", 50)
    return f, mates


def lua_clash(rel, feels):
    """LY.clash: why one won't travel with the other, from its row and running feelings ({id}), or None."""
    if not isinstance(rel, dict):
        return None
    if "betrayed" in feels or "resents" in feels:
        return "grudge"
    if _n(rel.get("liking")) <= CLASH_LIKING:
        return "dislike"
    if _n(rel.get("trust")) <= CLASH_TRUST:
        return "distrust"
    return None


class Loyalty:
    """The engine's side of loyalty: answers "will you wait for me", companions who clash, groups' targets."""

    def __init__(self, mem, mind, community=None):
        self.mem = mem
        self.mind = mind
        self.community = community
        self.answered = 0

    # -------------------------------------------------------------- what only the engine knows
    def remembered(self, npc, who):
        """(grudge, gratitude) from the people row, without making one."""
        db = getattr(self.mem, "db", None)
        if db is None or not M.is_person(who):
            return 0.0, 0.0
        row = db.execute("SELECT grudge, gratitude FROM people WHERE npc = ? AND who = ?", (npc, who)).fetchone()
        if row is None:
            return 0.0, 0.0
        return float(row[0] or 0), float(row[1] or 0)

    def promise_counts(self, npc, who, gt):
        """(kept, broken faded) waits in its promise store."""
        if self.mind is None:
            return 0, 0.0
        kept, broken = 0, 0.0
        for st in ("kept", "broken"):
            for p in self.mind.promises(npc, mine=False, state=st):
                if p["who"] != who or (p["what"] or "") not in LOYAL_KINDS:
                    continue
                if st == "kept":
                    kept += 1
                else:
                    broken += loyal_fade(1, (p["made_gt"] or gt) / 3600, gt / 3600)
        return kept, broken

    def heard(self, npc, who, gt):
        """What it saw and was told about who (-1..1, how sure folded in): mind.py evidence, promises left out."""
        if self.mind is None:
            return 0.0
        from .mind import TRUST_HALF_H
        rows = self.mind.db.execute("SELECT w, gt, kind FROM evidence WHERE npc=? AND who=?", (npc, who)).fetchall()
        total, n, killer = 0.0, 0, False
        for w, t, kind in rows:
            if kind in HEARD_SKIP:
                continue
            if kind == "killed someone":
                killer = True
            total += w * 0.5 ** (max(0.0, gt - t) / 3600 / TRUST_HALF_H)
            n += 1
        if killer:
            return -1.0
        sure = 1 - 0.7 ** n
        if n == 0 or sure < HEARD_MIN_SURE:
            return 0.0
        return max(-1.0, min(1.0, _math.tanh(total / 30) * sure))

    def engine_facts(self, npc, who, f, gt):
        """Lua's facts with what only the engine remembers on top (a copy)."""
        g = dict(f)
        grudge, gratitude = self.remembered(npc, who)
        if grudge >= ENGINE_GRUDGE_AT:
            g["resents"] = max(_n(g.get("resents")), 1)
        if gratitude >= GRATEFUL_AT:
            g["grateful"] = max(_n(g.get("grateful")), 1)
        kept, broken = self.promise_counts(npc, who, gt)
        g["kept"] = max(_n(g.get("kept")), kept)
        g["broken"] = max(_n(g.get("broken")), broken)
        g["heard"] = self.heard(npc, who, gt)
        return g

    # -------------------------------------------------------------- the questions
    def answer_wait(self, npc, who, f, gt):
        score, band, why, sign = loyal_answer(self.engine_facts(npc, who, f, gt))
        ans = {"k": "wait", "who": who, "v": round(score, 1), "band": band}
        if why is not None:
            ans["why"], ans["s"] = why, sign
        return ans

    def clashes(self, npc, mates, snaps, gt):
        """[(holder, other, why)]: bad blood between npc and each mate, from what the engine remembers (a grudge,
        what it saw the other do) or the snapshots show."""
        from .bonds import active
        out = []
        for m in mates:
            if m == npc:
                continue
            for a, b in ((npc, m), (m, npc)):
                why = None
                grudge, _g = self.remembered(a, b)
                if grudge >= ENGINE_GRUDGE_AT:
                    why = "grudge"
                elif self.heard(a, b, gt) <= HEARD_DISTRUST:
                    why = "distrust"
                else:
                    snap = snaps.get(a)
                    rel = (snap[0].get("rel") or {}).get(b) if snap else None
                    if isinstance(rel, dict):
                        why = lua_clash(rel, set(active(rel, gt / 3600)))
                if why is not None:
                    out.append((a, b, why))
        return out

    def on_event(self, npc, who, text, snaps, gt):
        """One "loyalty" event: [(call npc, args)] to send back (maybe none)."""
        text = str(text or "")
        head = text.split(" ", 1)[0]
        kind, _, what = head.partition(":")
        if kind == "ask" and what == "wait":
            q = ask_facts(text)
            if q is None or not M.is_person(who):
                return []
            f, mates = q
            out = [(npc, self.answer_wait(npc, who, f, gt))]
            for holder, other, why in self.clashes(npc, mates, snaps, gt):
                out.append((holder, {"k": "clash", "b": other, "v": True, "why": why}))
            self.answered += 1
            log.info("loyalty %s about %s: %s (%s)", npc, who, out[0][1]["band"], out[0][1].get("why"))
            return out
        if kind == "ask" and what in ("fac", "facp"):
            if not isinstance(who, str) or not who:
                return []
            from .community import faction_target
            v = faction_target(self, what, text, who, snaps, gt)
            return [] if v is None else [(npc, {"k": "fac", "b": who, "v": round(v, 1)})]
        if self.mind is None or not M.is_person(who) or what not in LOYAL_KINDS + ("road",):
            return []
        if kind == "promise":
            # a new wait: older open ones for the same person are over (no blame), this one stays open until Lua
            # says kept or broken (no due time: Lua's clock pauses while the player is offline, ours would not)
            self._close(npc, who, "void")
            self.mind.promise(npc, who, False, what, gt, None)
        elif kind == "kept":
            if self._close(npc, who, "kept"):
                self.mind.add_evidence(npc, who, PROMISE_EVIDENCE["kept"], "kept a promise", gt, "seen")
        elif kind == "broken":
            if not self._close(npc, who, "broken"):
                # an engine that missed the promise (it started later): the broken one still counts
                self.mind.promise(npc, who, False, what, gt, None)
                self._close(npc, who, "broken")
            self.mind.add_evidence(npc, who, PROMISE_EVIDENCE["broken"], "broke a promise", gt, "seen")
        elif kind == "drop":
            self._close(npc, who, "void")
        return []

    def _close(self, npc, who, state):
        """Settle the open wait promises from who to npc. True = there was one."""
        cur = self.mind.db.execute(
            "UPDATE promises SET state=? WHERE npc=? AND who=? AND mine=0 AND state='open' AND what IN (?, ?, ?)",
            (state, npc, who) + LOYAL_KINDS)
        self.mind.db.commit()
        return cur.rowcount > 0
