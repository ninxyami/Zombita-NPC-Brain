"""Standing against a boss (lane PULSEBOSS 12-12): one weighed decision for survivors and hostile NPCs.

Nin 12-12: "naturally survivors can do that too but it depends on their personality ... same with hostiles. but since
crows dont have any of that naturally they are superior"; "hostiles are definitely better than survivors given
experience and everything"; and "brave and clever was an example hahaha think about immersion". So nothing here is a
two-trait gate. Whether someone stands comes from the whole person and the moment, the way a person decides:

  who they are     courage (personality + its sources), how much they plan (background, earned traits), discipline,
                   traits and scars, values (loyalty, mercy), fears, lessons from past deaths
  who is at stake  kin, a partner, a best friend near the boss (protecting family can make a coward stand); a friend
                   this kind of boss killed before (revenge, or a freeze)
  how they feel    the strongest emotion now (angry, terrified, grieving...), wounds, exhaustion
  the situation    cornered or not, a way out, who is with them, a player leading, a gun and ammo, fire, home close
  the group        a leader who rallies, a hothead who charges, panic that spreads, a friend falling

and it unfolds: hesitation, a change of mind, breaking when a friend falls, a desperate last stand, dragging a hurt
friend away. Each answer carries a bark situation so the group argues out loud ("Are you crazy?!" / "Cover me!").

The ladder holds on average (the bench, engine_bench/boss_ladder.py, shows it): Crows (no personality: trained men,
ZNS_CrowBoss + crows.py) > hostile simulator NPCs (fight experience: a lower bar, better tactics) > survivors. Most
survivor attempts still end in a retreat or worse: bosses are never made easier, a hit only lands through the boss's
own damage (ZombitaBoss.npcHit on the Lua side).

The Lua mirror is server/ZNS/ZNS_BossStand.lua (same numbers; python/tests/test_boss_stand.py runs both on the same
cases). Brain first: Lua sends `bossStand` (one group near a boss), the Brain answers with call fn "bossStand"; with
no Brain, Lua's mirror decides. Pure stdlib.
"""
import math
import zlib

from .boss_tactics import BossTactics, bucket, gear_of

MODES = ("flee", "freeze", "hesitate", "support", "fight", "laststand", "rescue")
# how well each tier follows the learned tactics (1 = a Crow's drill) and the bar it needs to stand at all
TIERS = {
    "crow": {"bar": -9.0, "drill": 1.0, "base": 0.6},       # crows: ZNS_CrowBoss decides (the model + the squad)
    "hostile": {"bar": 0.9, "drill": 0.8, "base": 0.0},   # fight experience: a lower bar, closer to the drill
    "survivor": {"bar": 1.2, "drill": 0.55, "base": 0.0},
}
HESITATE_BAND = 0.18
HOPELESS = 0.25
HOPELESS_NEVER = 0.15       # under this nobody chooses the fight (cornered, family and a friend on the ground aside)        # within this under the bar: hesitate (a second look in a few seconds)
REVIEW_S = 3                # a stand is weighed again this often (Lua: ZNS_BossStand.REVIEW_MS)
ALONE_RUNS = True           # one NPC alone runs (unless cornered): a lone NPC doesn't stand a chance

# weights (the Lua mirror has the same table: W in ZNS_BossStand.lua)
W = {
    "courage": 1.0, "plan": 0.35, "discipline": 0.3,
    "protect": 0.9,                 # kin / partner / best friend near the boss
    "revenge_angry": 0.45,          # a friend this kind killed, and angry now
    "revenge_scared": -0.35,        # ... and scared now: it freezes them
    "angry": 0.35, "terrified": -0.75, "scared": -0.4, "grieving": -0.15, "calm": 0.1,
    "fear": -0.7,                   # a fear of monsters / bosses (L10)
    "hurt": -0.6,                   # (1 - hp share)
    "tired": -0.3,
    "ally": 0.15, "ally_max": 0.45,
    "player": 0.3,                  # a player leading or fighting beside them
    "leader": 0.25,                 # their leader stands
    "panic": -0.25,                 # each one near who broke and ran (max 3)
    "friend_fell": -0.45,           # someone they care about went down this fight
    "gun": 0.15, "fire": 0.1,
    "odds": 1.1,                    # (odds - 0.5) * plan: the clever read the fight
    "hopeless": -1.2,               # odds under HOPELESS: everyone senses it, planners more (x 0.4 + 0.6 plan)
    "home": 0.15,                   # home is right there
    "lesson": -0.2,                 # died to a boss before (lane C's rec.lessons)
    "trait": {"brave": 0.35, "veteran": 0.3, "protector": 0.25, "hothead": 0.3, "survivor": 0.1,
              "coward": -0.5, "fragile": -0.3, "haunted": -0.25, "steady": 0.2, "reckless": 0.35},
}


def _f(d, k, default=0.0, lo=0.0, hi=1.0):
    try:
        v = float(d.get(k, default))
    except (TypeError, ValueError):
        return default
    if v != v:
        return default
    return max(lo, min(hi, v))


def noise(seed, salt=""):
    """A stable small wobble per person and moment (-0.12..0.12): people differ, the same person doesn't flicker."""
    h = zlib.crc32(("%s|%s" % (seed, salt)).encode("utf-8"))
    return ((h % 2001) / 1000.0 - 1.0) * 0.12


def weigh(p, tier="survivor", odds=0.5):
    """One person in one moment -> {score, bar, mode, drill, why: [reason keys], bark}.

    p (all optional, numbers 0..1 unless said): courage, plan, discipline, traits (list), protect (someone they love is
    near the boss), revenge (this kind killed a friend), emotion ("angry" ...) + emo (its strength), fear, hp (0..100),
    tired, allies (others standing within 12 tiles), player (a player leads / fights with them), leader (their leader
    stands), panic (how many near broke and ran), friend_fell, gun, fire, home, lesson, cornered, way_out, ally_down
    (a hurt friend lies near), loyalty, mercy, seed (the NPC id), t (the review number: a new wobble each review)."""
    T = TIERS.get(tier, TIERS["survivor"])
    why = []
    s = T["base"]
    courage, plan = _f(p, "courage", 0.4), _f(p, "plan", 0.3)
    s += W["courage"] * courage + W["plan"] * plan + W["discipline"] * _f(p, "discipline", 0.3)
    traits = p.get("traits") or []
    for tr in traits:
        if tr in W["trait"]:
            s += W["trait"][tr]
            why.append(tr)
    protect = _f(p, "protect")
    if protect > 0:
        s += W["protect"] * protect
        why.append("protect")
    emo, es = str(p.get("emotion") or "calm"), _f(p, "emo", 0.5)
    if p.get("revenge"):
        if emo == "angry":
            s += W["revenge_angry"]
            why.append("revenge")
        elif emo in ("scared", "terrified"):
            s += W["revenge_scared"]
            why.append("haunted_by_it")
    if emo in ("angry", "terrified", "scared", "grieving", "calm"):
        s += W[emo] * (es if emo != "calm" else 1.0)
        if emo != "calm":
            why.append(emo)
    fear = _f(p, "fear")
    if fear > 0:
        s += W["fear"] * fear
        why.append("fear")
    hp = _f(p, "hp", 100, 0, 100)
    s += W["hurt"] * (1 - hp / 100.0) + W["tired"] * _f(p, "tired")
    allies = int(_f(p, "allies", 0, 0, 20))
    s += min(W["ally_max"], W["ally"] * allies)
    if p.get("player"):
        s += W["player"]
        why.append("player_leads")
    if p.get("leader"):
        s += W["leader"]
        why.append("rallied")
    panic = int(_f(p, "panic", 0, 0, 3))
    if panic:
        s += W["panic"] * panic
        why.append("panic")
    if p.get("friend_fell"):
        s += W["friend_fell"] * (1 - 0.5 * courage)
        why.append("friend_fell")
    if p.get("gun"):
        s += W["gun"]
    if p.get("fire"):
        s += W["fire"]
    if p.get("home"):
        s += W["home"]
    if p.get("lesson"):
        s += W["lesson"]
        why.append("lesson")
    s += W["odds"] * (odds - 0.5) * plan
    if odds < HOPELESS:
        s += W["hopeless"] * (HOPELESS - odds) / HOPELESS * (0.4 + 0.6 * plan)
        why.append("hopeless")
    s += noise(p.get("seed", "?"), p.get("t", 0))
    bar = T["bar"]
    drill = round(T["drill"] * (0.5 + 0.5 * plan), 3)
    cornered = bool(p.get("cornered")) and not p.get("way_out", False)
    mode, bark = _mode(s, bar, p, courage, plan, emo, es, allies, cornered, protect, why, odds)
    return {"score": round(s, 3), "bar": bar, "mode": mode, "drill": drill, "why": why[:6], "bark": bark}


def _mode(s, bar, p, courage, plan, emo, es, allies, cornered, protect, why, odds=0.5):
    alone = allies == 0 and not p.get("player")
    # nothing anyone could do (the Tank with ordinary guns): only the cornered and those guarding family stay; the
    # rest help the others away (the Lua side declines the fight: ZNS_BossFight HOPELESS)
    if odds < HOPELESS_NEVER and not cornered and protect <= 0 and not p.get("ally_down"):
        return ("flee", "boss_are_you_crazy" if s >= bar else "boss_flee")
    # a hurt friend on the ground near the boss: the loyal and the kind drag them away (if they can stand it at all)
    if p.get("ally_down") and s >= bar - 0.35 and (_f(p, "loyalty") + _f(p, "mercy")) >= 0.9:
        why.append("ally_down")
        return "rescue", "boss_rescue"
    if cornered:
        if s >= bar - 0.6 or protect > 0 or courage >= 0.35:
            why.append("cornered")
            return "laststand", "boss_laststand"
        return "freeze", "boss_freeze"
    if alone and ALONE_RUNS:
        why.append("alone")
        if emo == "terrified" and es >= 0.7 and courage < 0.3:
            return "freeze", "boss_freeze"
        return "flee", "boss_flee"
    if s >= bar:
        # how they stand: up close (the brave), from range and safety (the planners), the learned way (both)
        if plan >= courage + 0.25 or (p.get("gun") and plan >= 0.5 and courage < 0.5):
            return "support", "boss_cover_me"
        return "fight", "boss_stand" if courage >= 0.6 else "boss_cover_me"
    if s >= bar - HESITATE_BAND:
        return "hesitate", "boss_hesitate"
    if emo == "terrified" and es >= 0.7 and courage < 0.3:
        return "freeze", "boss_freeze"
    if allies > 0 and s < bar - 0.6:
        return "flee", "boss_are_you_crazy"
    return "flee", "boss_flee"


def group(members, kind, bt=None, tier="survivor"):
    """A group near a boss: weigh each member with the others' answers in mind (one rally / panic pass), then the
    group's own story: a leader who stands rallies; a hothead goes first; one who breaks pulls the shaky with them.
    members: [{id, leader (bool: this one leads), ...weigh() inputs}] -> {id: answer}, events [str]."""
    bt = bt or BossTactics.load()
    out, events = {}, []
    # first pass: alone
    for m in members:
        n = 1 + int(_f(m, "allies", 0, 0, 20))
        guns = 1 if m.get("gun") else 0
        odds = bt.plan(kind, n, guns, 1 - guns)["base"]
        out[m["id"]] = weigh(m, tier, odds)
    stands = [m for m in members if out[m["id"]]["mode"] in ("fight", "support", "laststand", "rescue")]
    runs = [m for m in members if out[m["id"]]["mode"] in ("flee", "freeze")]
    leader_stands = any(m.get("leader") for m in stands)
    hothead = next((m for m in stands if "hothead" in (m.get("traits") or []) or "reckless" in (m.get("traits") or [])),
                   None)
    if leader_stands:
        events.append("rally")
    if hothead is not None:
        events.append("hothead_first")
    if runs:
        events.append("someone_breaks")
    # second pass: the others' answers move the shaky
    n_stand = len(stands)
    final = {}
    for m in members:
        q = dict(m)
        q["allies"] = max(0, n_stand - (1 if m in stands else 0))
        q["leader"] = leader_stands and not m.get("leader")
        q["panic"] = min(3, len([r for r in runs if r is not m]))
        gn = sum(1 for x in stands if x.get("gun"))
        odds = bt.plan(kind, max(1, n_stand + (0 if m in stands else 1)), gn, max(0, n_stand - gn))["base"]
        q["t"] = 1
        final[m["id"]] = weigh(q, tier, odds)
    stands2 = [m for m in members if final[m["id"]]["mode"] in ("fight", "support", "laststand", "rescue")]
    if len(stands2) == 1 and not any(m.get("player") for m in members):
        lone = stands2[0]
        if final[lone["id"]]["mode"] != "laststand":
            final[lone["id"]] = dict(final[lone["id"]], mode="flee", bark="boss_flee", why=final[lone["id"]]["why"] +
                                     ["left_alone"])
            events.append("left_alone")
    return final, events


# ------------------------------------------------------------------------------------------------- the bridge side
# Lua (ZNS_BossFight.askBrain) sends `bossStand` {npc = "~bst:<boss id>", aid, d = {k = kind, g = rows}} once a group
# first meets a boss (and again when a friend falls); each row is
#   [id, tier ("s" survivor | "h" hostile), courage, plan, discipline, hp, tired, emotion, emo, fear, protect, revenge,
#    gun, player, leader, cornered, lesson, traits ("a,b")]
# and gets back call fn "bossStand" {aid, v, ids, m (modes), s (scores), ev (group events)}. Lua keeps each answer a
# few seconds (BF.BRAIN_MS) and the boss-reactions lane's BR.stance reads it first; no answer = Lua's own stance.
MAX_GROUP = 8
ROW_KEYS = ("id", "tier", "courage", "plan", "discipline", "hp", "tired", "emotion", "emo", "fear", "protect",
            "revenge", "gun", "player", "leader", "cornered", "lesson", "traits")


def row_person(row):
    p = {}
    for i, k in enumerate(ROW_KEYS):
        if i < len(row):
            p[k] = row[i]
    for k in ("revenge", "gun", "player", "leader", "cornered", "lesson"):
        p[k] = p.get(k) in (1, True, "1")
    t = p.get("traits")
    p["traits"] = [x for x in str(t).split(",") if x] if t else []
    p["id"] = str(p.get("id"))[:64]
    p["seed"] = p["id"]
    p["tier"] = "hostile" if p.get("tier") == "h" else "survivor"
    return p


class BossStandBrain:
    """`bossStand` lines in, the group's answers out."""

    def __init__(self, bt=None):
        self.bt = bt or BossTactics.load()
        self.stats = {"asks": 0, "bad": 0}

    def on_stand(self, npc, msg):
        d, aid = msg.get("d"), msg.get("aid")
        if not isinstance(d, dict) or not isinstance(aid, int) or isinstance(aid, bool):
            self.stats["bad"] += 1
            return None
        rows = d.get("g") if isinstance(d.get("g"), list) else []
        members = [row_person(r) for r in rows[:MAX_GROUP] if isinstance(r, list) and r]
        if not members:
            return None
        self.stats["asks"] += 1
        n = len(members)
        for m in members:
            m["allies"] = n - 1
        kind = str(d.get("k") or "boss")[:24]
        # hostiles and survivors in one group (a raid party meeting it with captives?) weigh by their own tier
        out_ids, out_m, out_s, events = [], [], [], []
        for tier in ("hostile", "survivor"):
            part = [m for m in members if m["tier"] == tier]
            if not part:
                continue
            ans, ev = group(part, kind, self.bt, tier)
            events += [e for e in ev if e not in events]
            for m in part:
                out_ids.append(m["id"])
                out_m.append(ans[m["id"]]["mode"])
                out_s.append(ans[m["id"]]["score"])
        return {"aid": aid, "v": 1, "ids": out_ids, "m": out_m, "s": out_s, "ev": ",".join(events)[:60]}
