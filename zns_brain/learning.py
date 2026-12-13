"""The learning loop (lane LEARN, 12-12; docs/LANE_LEARN_2026-12-12.md). Nin: "so they can learn from their mistakes
and understand what they are doing wrong. and slowly get better."

Every danger moment an NPC lives through becomes one experience row: the situation, what it chose and how it went.
Each NPC keeps a small table of tactic values by situation, which starts from what real players do (the Pulse priors),
its personality and its fight style, and shifts slowly toward what worked for this NPC.

  experience   `danger` lines (ZNS_DangerPlan, every 2 s while in danger) are gathered per NPC; `dangerEnd` (or its own
               death in the middle of one) closes the moment: one learn_exp row
  situation    crowd (1, 2, 3-4, 5+), armed (none, melee, gun), hp (ok, hurt, low), allies (0/1), place (out, or the room
               kind: kitchen, bathroom, bedroom, living room, garage, hallway, shop, room; "boss" with a boss)
  tactics      stand, shove, hold (a door, the house), leave, gun, group (fight back to back)
  outcome      died, downed, bitten, hurt, fled, hid, fought (+ kills): a utility in -1..0.7
  values       the NPC's residual over its prior (how much better or worse a tactic went than it expected), by tactic, at
               three levels (any situation, crowd+armed+hp, + place and allies). A level shrinks toward the coarser one
               (PRIOR_N weighted fights of evidence = half way). The table never runs away: utilities are bounded, the
               evidence per row is capped (N_CAP: old fights fade), and the tilt sent to Lua is clamped.
  mistakes     a death or a downing teaches strongly (weight 2.5 / 2.0), a bite 1.6, a wound 0.8, a clean win a little
               (0.25)
  others       mostly individual (coordinator 12-12), and only through real channels, weaker by distance: an ally
               who saw it (near, in the danger line's friends) 0.5; told by the one it happened to (its close friends,
               or after its comeback when it died) or by a close friend who saw it 0.3; talk going round to its other
               friends 0.15. One hop, once a game hour per listener. Personality scales what it hears (uptake 0.4-1.6:
               brave or impatient ones shrug advice off, timid ones over-learn). A rumour about a house can become a
               superstition ("that house is cursed": nervous there), which its own good moment there undoes
  who keeps it a cast member keeps its knowledge through its deaths (its skills reset, Nin's rule); any other NPC keeps
               it while it lives. Crows learn as a squad: each Crow's fight also goes to its band's table at 0.9, and
               every Crow reads its band's table too; they learn 1.6x as fast, hostiles 1.25x (Nin's ladder: Crows >
               hostiles > survivors)
  use          the danger plan gets a learned tilt: its courage (plan.brave, as today), a mode change only when the
               lesson is strong (fight -> retreat, or holding the house), and `lt` = { c, out, hold, shove, gun, grp }
               for lane C's fight code. Never damage, never the number it takes on, never a floor: Lua's survival rules
               run after. No lessons = no tilt = exactly today's plan
  words        `call learn` { v, say, l2, l3, n, d, w0, w1 } at most once a game hour per NPC (and soon after a
               strong lesson); the top lesson also goes to Lua's memory ring as a `fact`, and a new top lesson is said
               out loud once (a `say` line, at most once a game day: "I don't fight in kitchens anymore.")
  research     learn_exp (every moment), learn_curve (every fight: fights so far, good-outcome rate early and lately,
               the tilt), `python -m zns_brain.learning curves <db>` writes them as CSV

Switches: the setting `npc_learning` (zns_brain.cfg, default on) and Lua's live staff flag `npcLearning` (an event
"learnFlag" on/off). Off = no tilt, no call, no fact: NPCs act as before. Experience rows are still kept (research), and
the values still learn, so switching on later uses what they lived through.
"""

import logging
import math
import time

log = logging.getLogger("zns_brain.learning")

ARMS = ("stand", "shove", "hold", "leave", "gun", "group")
CROWDS = {"1": 1.0, "2": 2.0, "3-4": 3.5, "5+": 6.0}
TAKE = {"none": 1, "melee": 2, "gun": 3}          # = danger.TAKE (ZNS_FightData.MAX_TAKE)
HP_PEN = {"ok": 0.0, "hurt": 0.15, "low": 0.4}

# outcomes: utility and weight (mistakes weigh more)
U = {"died": -1.0, "downed": -0.8, "bitten": -0.7, "hurt": -0.3, "fled": 0.15, "hid": 0.25, "fought": 0.3}
W = {"died": 2.5, "downed": 2.0, "bitten": 1.6, "hurt": 0.8, "fled": 0.4, "hid": 0.4, "fought": 0.3}
W_CLEAN = 0.25            # a clean win (it killed them all, no wound): teaches a little
U_KILL = 0.1              # each kill (up to 3) adds this to a fight's utility
U_CLEAN = 0.1             # and a clean win this
U_MAX = 0.7
BAD = ("died", "downed", "bitten", "hurt")
STRONG = ("died", "downed", "bitten")

PRIOR_N = 8.0             # weighted fights of evidence that move a level half way from the one above it
N_CAP = 40.0              # a row's evidence past this fades (scaled down): it keeps learning, it never freezes
KIND_RATE = {"crow": 1.6, "hostile": 1.25, "survivor": 1.0}
# second-hand lessons, weaker by distance (coordinator 12-12: mostly individual, no hive mind but the Crows')
SAW = 0.5                 # it was there and saw it happen
TOLD = 0.3                # told by the one it happened to (after its comeback, if it died) or by a close friend
RUMOUR = 0.15             # heard as talk going round
BAND_SHARE = 0.9          # a Crow's fight into its band's table (the squad's debrief: fast and almost whole)
GOSSIP_GAP_S = 3600       # game s: a listener hears at most one story an hour
GOSSIP_MAX = 6            # people told about one moment
FRIEND_LIKING = 25        # rec.rel liking that makes someone a friend (rumour reaches them)
CLOSE_LIKING = 50         # ... a close friend (it tells them itself), or trust this high:
CLOSE_TRUST = 60
UPTAKE_MIN, UPTAKE_MAX = 0.4, 1.6   # personality: stubborn or proud shrug advice off, cautious or anxious over-learn
UPTAKE_TYPE = {"coward": 1.4, "medic": 1.15, "survivor": 1.1, "grump": 0.6, "fighter": 0.7, "reckless": 0.6,
               "protector": 0.85, "loner": 0.8}
SUPERSTITION_P = 0.3      # a rumour about a house turns into "that house is cursed" this often (x its uptake)
SUPER_CELL = 10           # tiles: the house a superstition is about
SUPER_C = -6              # courage near a house it thinks is cursed
SUPER_MAX = 8             # superstitions one NPC holds at most (the oldest goes)

C_GAIN = 12.0             # courage points per unit of (stand residual - leave residual)
C_MAX = 12                # the learned courage never goes past this either way
OUT_GAIN = -25.0          # hp break-off shift per unit of stand residual (worse standing = leave earlier)
OUT_MIN, OUT_MAX = -10, 15
LEAN_GAIN = 4.0           # shove / gun / group leanings per unit of their residual over standing's
RETREAT_AT = -8           # a learned courage this low turns a planned fight into a retreat (never a help)
HOLD_BY = 0.12            # holding the house this much better than its other choice: hold

SEND_GAP_S = 3600         # game s between two `learn` calls for one NPC
STRONG_GAP_S = 600        # ... after a strong lesson, this soon
SAY_GAP_S = 86400         # game s: a new lesson said out loud at most once a game day
MOMENT_STALE_S = 300      # game s: a moment with no line this long is dropped (its body went away)
EARLY_N = 10              # fights that make up its "early" win rate
RECENT_N = 10             # and its "lately" one
LESSON_MIN_N = 1.5        # evidence (weighted fights) before a lesson is said
LESSON_MIN_D = 0.12       # and how far from its prior the tactic must have gone
LEVEL_SAY = {0: 0.6, 2: 1.0, 4: 1.2}   # by level (key's "|" count): which lesson it says first

ROOM_WORDS = (("kitchen", "kitchen"), ("bath", "bathroom"), ("toilet", "bathroom"), ("bed", "bedroom"),
              ("living", "livingroom"), ("lounge", "livingroom"), ("garage", "garage"), ("storage", "garage"),
              ("shed", "garage"), ("hall", "hall"), ("corridor", "hall"), ("store", "shop"), ("shop", "shop"),
              ("grocer", "shop"), ("mart", "shop"), ("pharmac", "shop"), ("restaurant", "shop"), ("bar", "shop"),
              ("office", "shop"))
PLACE_WORDS = {"kitchen": "kitchens", "bathroom": "bathrooms", "bedroom": "bedrooms", "livingroom": "living rooms",
               "garage": "garages", "hall": "hallways", "shop": "shops", "room": "small rooms", "out": "the open",
               "boss": "that thing"}
CROWD_WORDS = {"1": "one", "2": "two", "3-4": "three or four", "5+": "a crowd"}


def num(v, d=None):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def room_kind(name):
    n = str(name or "").lower()
    for w, k in ROOM_WORDS:
        if w in n:
            return k
    return "room"


def crowd_of(z):
    z = int(num(z, 1) or 1)
    return "1" if z <= 1 else "2" if z == 2 else "3-4" if z <= 4 else "5+"


def hp_of(hp):
    hp = num(hp, 100)
    return "ok" if hp >= 70 else "hurt" if hp >= 40 else "low"


def keys(s):
    """The three levels of a situation, coarse to fine."""
    return ("*", "%s|%s|%s" % (s["crowd"], s["armed"], s["hp"]),
            "%s|%s|%s|%s|%d" % (s["crowd"], s["armed"], s["hp"], s["place"], 1 if s["allies"] else 0))


def kind_of(rec, band=None):
    rec = rec or {}
    if band or isinstance(rec.get("crow"), dict):
        return "crow"
    return "hostile" if rec.get("kind") == "hostile" else "survivor"


def utility(how, kills=0, zmax=None):
    if how != "fought":
        return U.get(how, 0.0)
    k = int(num(kills, 0) or 0)
    u = U["fought"] + U_KILL * min(3, k)
    if zmax is not None and k >= zmax > 0:
        u += U_CLEAN
    return min(U_MAX, u)


def weight(how, kills=0, zmax=None):
    if how == "fought" and zmax is not None and int(num(kills, 0) or 0) >= zmax > 0:
        return W_CLEAN
    return W.get(how, 0.3)


def good(how):
    return how in ("fought", "fled", "hid")


# ------------------------------------------------------------------ the prior (what it expects before any fight)
def prior_values(s, persona=None, pulse=None):
    """Expected utility of each tactic in situation s, before experience: plain rules from the fight numbers, real
    players' hurt risk and room danger (Pulse, when given), the NPC's bravery and style. None = not open to it."""
    persona = persona or {}
    zc = CROWDS.get(s["crowd"], 1.0)
    over = max(0.0, zc - TAKE.get(s["armed"], 1))
    stand = 0.35 - 0.3 * over - HP_PEN.get(s["hp"], 0.0) + (0.1 if s["allies"] else 0.0)
    if pulse:
        stand -= clamp(num(pulse.get("risk_over"), 0.0), -0.2, 0.3)
        stand -= clamp(0.05 * (num(pulse.get("room_mult"), 1.0) - 1.0), 0.0, 0.25)
    v = {"stand": stand,
         "shove": stand + (0.05 if zc <= 2 else -0.08),
         "leave": 0.15 + (0.1 if s["hp"] == "low" else 0.0) - (0.05 if s["allies"] else 0.0),
         "hold": (0.25 - 0.08 * max(0.0, zc - 4)) if s["place"] not in ("out", "boss") else None,
         "gun": (stand + (0.12 if zc >= 3 else -0.05)) if s["armed"] == "gun" else None,
         "group": (stand + 0.12) if s["allies"] else None}
    b = clamp((num(persona.get("bravery"), 50) - 50) / 50.0, -1.0, 1.0)
    v["stand"] += 0.08 * b
    v["shove"] += 0.08 * b
    v["leave"] -= 0.08 * b
    st = persona.get("style")
    if st == "keeper" and 2 <= zc <= 3.5:
        v["stand"] += 0.05
    elif st == "brawler":
        v["shove"] += 0.08
    elif st == "runner":
        v["leave"] += 0.1
        v["stand"] -= 0.05
    elif st == "counter" and v["hold"] is not None:
        v["hold"] += 0.05
        v["leave"] += 0.03
    elif st == "shooter" and v["gun"] is not None:
        v["gun"] += 0.08
    return {a: (None if x is None else clamp(x, -1.0, 1.0)) for a, x in v.items()}


# ------------------------------------------------------------------ the store
class Learning:
    def __init__(self, db, priors=None, enabled=True, clock=time.time):
        self.db = db
        self.priors = priors
        self.enabled = enabled          # the setting npc_learning
        self.live = True                # Lua's live flag npcLearning
        self.clock = clock
        self.moments = {}               # npc -> the danger moment being gathered
        self.heard_at = {}              # npc -> gt it last heard a story (gossip)
        self.sent = {}                  # npc -> (gt, signature) of its last learn call
        self.strong_at = {}             # npc -> gt of its last strong lesson
        self.said = {}                  # npc -> (gt, line) it last said out loud
        self.to_tell = {}               # cast npc -> its death story, told to its close friends once it is back
        self.stats = {"moments": 0, "tilted": 0, "calls": 0, "saw": 0, "told": 0, "rumour": 0, "band": 0, "wiped": 0,
                      "kept": 0}
        db.executescript("""
        CREATE TABLE IF NOT EXISTS learn_exp (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, gt REAL, npc TEXT,
            cast_id TEXT, kind TEXT, band TEXT, crowd TEXT, place TEXT, armed TEXT, hp TEXT, allies INTEGER,
            night INTEGER, boss TEXT, zmax INTEGER, arm TEXT, plan TEXT, tilt INTEGER, how TEXT, kills INTEGER,
            secs REAL, u REAL, w REAL, src TEXT);
        CREATE INDEX IF NOT EXISTS learn_exp_npc ON learn_exp (npc, gt);
        CREATE TABLE IF NOT EXISTS learn_value (owner TEXT NOT NULL, key TEXT NOT NULL, arm TEXT NOT NULL,
            n REAL DEFAULT 0, s REAL DEFAULT 0, gt REAL, PRIMARY KEY (owner, key, arm));
        CREATE TABLE IF NOT EXISTS learn_owner (npc TEXT PRIMARY KEY, name TEXT, cast_id TEXT, kind TEXT, band TEXT,
            bravery REAL, style TEXT, fights INTEGER DEFAULT 0, hist TEXT DEFAULT '', early TEXT DEFAULT '',
            deaths INTEGER DEFAULT 0, gt REAL);
        CREATE TABLE IF NOT EXISTS learn_heard (id INTEGER PRIMARY KEY AUTOINCREMENT, npc TEXT, about TEXT,
            about_name TEXT, src TEXT, key TEXT, arm TEXT, how TEXT, place TEXT, crowd TEXT, gt REAL);
        CREATE INDEX IF NOT EXISTS learn_heard_npc ON learn_heard (npc, gt);
        CREATE TABLE IF NOT EXISTS learn_super (npc TEXT NOT NULL, cx INTEGER NOT NULL, cy INTEGER NOT NULL,
            about_name TEXT, place TEXT, gt REAL, PRIMARY KEY (npc, cx, cy));
        CREATE TABLE IF NOT EXISTS learn_curve (npc TEXT, cast_id TEXT, kind TEXT, n INTEGER, early REAL,
            recent REAL, deaths INTEGER, tilt INTEGER, gt REAL, at REAL);
        CREATE INDEX IF NOT EXISTS learn_curve_npc ON learn_curve (npc, n);
        """)
        db.commit()

    # ------------------------------------------------------------------ on / off
    def on(self):
        return bool(self.enabled and self.live)

    @staticmethod
    def wants(msg):
        return msg.get("type") == "event" and msg.get("kind") == "learnFlag"

    def on_flag(self, msg):
        t = str(msg.get("text") or "").strip().lower()
        if t in ("on", "off"):
            if self.live != (t == "on"):
                log.info("learning loop %s (live flag npcLearning)", t)
            self.live = t == "on"

    # ------------------------------------------------------------------ who it is
    def persona(self, npc, rec, band=None, style=None):
        """Its owner row (made or refreshed from the snapshot), as a dict."""
        rec = rec or {}
        row = self.owner(npc)
        name = rec.get("name") if isinstance(rec.get("name"), str) else None
        cast = rec.get("cast") if isinstance(rec.get("cast"), str) else None
        bravery = num((rec.get("traits") or {}).get("bravery"))
        if band is None and isinstance(rec.get("crow"), dict) and isinstance(rec["crow"].get("key"), str):
            band = rec["crow"]["key"]
        kind = kind_of(rec, band)
        if row is None:
            self.db.execute("INSERT INTO learn_owner (npc, name, cast_id, kind, band, bravery, style, gt) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (npc, name, cast, kind, band, bravery, style, None))
            row = self.owner(npc)
        else:
            upd = {}
            if name and name != row["name"]:
                upd["name"] = name
            if cast and cast != row["cast_id"]:
                upd["cast_id"] = cast
            if bravery is not None and bravery != row["bravery"]:
                upd["bravery"] = bravery
            if band and band != row["band"]:
                upd["band"] = band
            if style and style != row["style"]:
                upd["style"] = style
            if kind != row["kind"] and (rec or band):
                upd["kind"] = kind
            if upd:
                self.db.execute("UPDATE learn_owner SET %s WHERE npc=?" % ", ".join(k + "=?" for k in upd),
                                tuple(upd.values()) + (npc,))
                row.update(upd)
        return row

    def owner(self, npc):
        cur = self.db.execute("SELECT npc, name, cast_id, kind, band, bravery, style, fights, hist, early, deaths, gt "
                              "FROM learn_owner WHERE npc=?", (npc,))
        r = cur.fetchone()
        if r is None:
            return None
        return dict(zip(("npc", "name", "cast_id", "kind", "band", "bravery", "style", "fights", "hist", "early",
                         "deaths", "gt"), r))

    def owners_of(self, row):
        """(table owner, read weight) pairs whose values it uses: its own, and a Crow's band."""
        out = [(row["npc"], 1.0)]
        if row.get("kind") == "crow" and row.get("band"):
            out.append(("band:" + row["band"], 1.0))
        return out

    def pulse_of(self, s, rec, d):
        """What real players' fights say about this situation (Pulse priors), or None."""
        P = self.priors
        if P is None or not getattr(P, "on", False):
            return None
        out = {}
        try:
            room = (d or {}).get("room")
            m = P.room_mult(room) if room else None
            if m is not None:
                out["room_mult"] = m
            models = getattr(P, "models", {}) or {}
            if "fight_hurt" in models:
                sit = P.sit(rec or {}, None, d or {}, P.need_scale())
                out["risk_over"] = models["fight_hurt"].prob(sit) - P.base_rate("fight_hurt")
        except Exception as e:                 # a model that can't read this row: the plain prior
            log.debug("pulse prior skipped: %s", e)
        return out or None

    # ------------------------------------------------------------------ the values
    def residuals(self, row, s, prior):
        """Per tactic: how much better (+) or worse (-) than expected it went for this NPC here, and the evidence."""
        out = {}
        owners = self.owners_of(row)
        ks = keys(s)
        q = "SELECT owner, key, arm, n, s FROM learn_value WHERE owner IN (%s) AND key IN (?, ?, ?)" % \
            ",".join("?" * len(owners))
        acc = {}
        wmap = dict(owners)
        for o, k, a, n, sm in self.db.execute(q, tuple(o for o, _ in owners) + ks):
            w = wmap.get(o, 1.0)
            e = acc.setdefault((k, a), [0.0, 0.0])
            e[0] += w * n
            e[1] += w * sm
        for a in ARMS:
            if prior.get(a) is None:
                continue
            est, ev = 0.0, 0.0
            for k in ks:
                n, sm = acc.get((k, a), (0.0, 0.0))
                est = (PRIOR_N * est + sm) / (PRIOR_N + n)
                ev = n
            out[a] = (est, ev)
        return out

    def add_value(self, owner, s, arm, r, w, gt):
        for k in keys(s):
            cur = self.db.execute("SELECT n, s FROM learn_value WHERE owner=? AND key=? AND arm=?",
                                  (owner, k, arm)).fetchone()
            n, sm = (cur if cur is not None else (0.0, 0.0))
            n, sm = n + w, sm + w * r
            if n > N_CAP:
                f = N_CAP / n
                n, sm = n * f, sm * f
            self.db.execute("INSERT INTO learn_value (owner, key, arm, n, s, gt) VALUES (?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(owner, key, arm) DO UPDATE SET n=excluded.n, s=excluded.s, gt=excluded.gt",
                            (owner, k, arm, n, sm, gt))

    def tilt_of(self, row, s, prior):
        """The learned tilt for situation s: { c, out, hold, shove, gun, grp } plus the residuals."""
        res = self.residuals(row, s, prior)
        d = {a: res[a][0] for a in res}
        ds, dl = d.get("stand", 0.0), d.get("leave", 0.0)
        t = {"c": int(round(clamp(C_GAIN * (ds - dl), -C_MAX, C_MAX))),
             "out": int(round(clamp(OUT_GAIN * ds, OUT_MIN, OUT_MAX))),
             "hold": 0}
        q = {a: prior[a] + d[a] for a in d}
        if "hold" in q:
            # only what it lived through makes it hold: it held a house here before and that went no worse than it
            # thought, and holding now beats its other choices by HOLD_BY (no evidence = no change from today's plan)
            if res["hold"][1] >= 1 and d["hold"] >= -0.05 and \
                    q["hold"] >= max(q.get("stand", -1.0), q.get("leave", -1.0)) + HOLD_BY:
                t["hold"] = 1
        for a, k in (("shove", "shove"), ("gun", "gun"), ("group", "grp")):
            # a leaning only from its own evidence for that tactic: one it never tried stays as it is
            if a in d and res[a][1] >= 1:
                t[k] = round(clamp(LEAN_GAIN * d[a], -1.0, 1.0), 1)
        return t, res, q

    # ------------------------------------------------------------------ Lua's lines
    def situation(self, m, rec=None, ctx=None):
        d0 = m["first"]
        place = "out"
        if m.get("boss"):
            place = "boss"
        elif d0.get("inside"):
            place = room_kind(d0.get("room"))
        hour = num((ctx or {}).get("hour"))
        return {"crowd": crowd_of(m.get("zmax") or d0.get("z")), "armed": d0.get("armed") if d0.get("armed") in TAKE
                else "none", "hp": hp_of(d0.get("hp")), "allies": bool(m.get("allies")), "place": place,
                "night": None if hour is None else (1 if hour >= 21 or hour < 6 else 0)}

    def on_danger(self, npc, d, rec, plan, gt, ctx=None):
        """A danger line: gathered into its moment; the plan comes back with the learned tilt (when on)."""
        if not isinstance(d, dict):
            return plan
        m = self.moments.get(npc)
        if m is None or gt - m["last"] > MOMENT_STALE_S:
            m = {"first": dict(d), "start": gt, "zmax": 0, "allies": set(), "fought": False, "plans": [],
                 "tilt": 0, "boss": None}
            self.moments[npc] = m
            self.stats["moments"] += 1
        m["last"] = gt
        if num(d.get("x")) is not None and "x" not in m:
            m["x"], m["y"] = d["x"], d.get("y")
        z = num(d.get("z"), 0) or len(d.get("near") or [])
        m["zmax"] = max(m["zmax"], int(z))
        if d.get("fighting"):
            m["fought"] = True
        for p in d.get("friends") or []:
            if isinstance(p, dict) and isinstance(p.get("who"), str) and not p.get("down"):
                m["allies"].add(p["who"])
        if isinstance(d.get("boss"), str):
            m["boss"] = d["boss"][:24]
        if isinstance(plan, dict) and plan.get("mode"):
            m["plans"].append(plan.get("mode"))
            del m["plans"][:-6]
        if plan is None or not isinstance(plan, dict):
            return plan
        row = self.persona(npc, rec)
        s = self.situation(m, rec, ctx)
        prior = prior_values(s, row, self.pulse_of(s, rec, d))
        t, res, q = self.tilt_of(row, s, prior)
        if self.cursed(npc, d.get("x"), d.get("y")) is not None:
            t["c"] = int(clamp(t["c"] + SUPER_C, -C_MAX, C_MAX))      # "that house is cursed": in, it's nervous
        m["tilt"] = t["c"]
        if not self.on() or all(v == 0 for v in t.values()):
            return plan
        return self.apply(plan, t, s, d, q)

    def apply(self, plan, t, s, d, q):
        """The plan with the tilt: courage, a mode change only when the lesson is strong, and lt for lane C."""
        plan = dict(plan)
        helping = plan.get("help") is not None
        plan["brave"] = int(clamp((plan.get("brave") or 0) + t["c"], -30, 30))
        if plan.get("mode") == "fight" and not helping and t["c"] <= RETREAT_AT:
            plan["mode"], plan["why"], plan["ttl"] = "retreat", "danger_crowd", 6
            plan.pop("target", None)
            plan.pop("guard", None)
        if t["hold"] and not helping and s["place"] not in ("out", "boss") and not d.get("fighting") and \
                plan.get("mode") in ("fight", "retreat"):
            plan["mode"], plan["why"], plan["ttl"] = "hold", "danger_hold", 6
            plan.pop("to", None)
            plan.pop("target", None)
            plan.pop("guard", None)
        plan["lt"] = {k: v for k, v in t.items() if v}
        plan["src"] = "learn"
        self.stats["tilted"] += 1
        return plan

    def arm_of(self, m, end, s):
        """What it did: Lua's own account (lane C's tac) first, else the plan it was following and how it ended."""
        tac = end.get("tac") if isinstance(end.get("tac"), dict) else {}
        how = end.get("how")
        fought = m["fought"] or how == "fought" or bool(tac.get("sh")) or bool(num(tac.get("gun"), 0))
        if num(tac.get("door"), 0) or (how == "hid" and "hold" in m["plans"] and s["place"] not in ("out", "boss")):
            return "hold"
        if not fought:
            if "hold" in m["plans"] and s["place"] not in ("out", "boss") and how in ("hid", "hurt", "bitten",
                                                                                     "downed", "died"):
                return "hold"
            if how in ("fled", "hid") or (m["plans"] and m["plans"][-1] == "retreat"):
                return "leave"
        if num(tac.get("gun"), 0) and s["armed"] == "gun":
            return "gun"
        if tac.get("grp") in ("hold", "fall") and s["allies"]:
            return "group"
        if (num(tac.get("sh"), 0) or 0) >= 2:
            return "shove"
        if not fought and not tac:
            return "leave" if not m["plans"] or m["plans"][-1] != "fight" else "stand"
        return "stand"

    def on_end(self, npc, end, rec, gt, snaps=None, ctx=None):
        """The moment is over (dangerEnd, or its death in the middle of one): learn. Returns the calls and facts to
        send: [(npc, "call", args) | (npc, "fact", (kind, text, key))]."""
        m = self.moments.pop(npc, None)
        if m is None:
            return []
        how = end.get("how")
        if end.get("dead") is True:
            how = "died"
        if how not in U:
            return []
        if isinstance(end.get("boss"), str):
            m["boss"] = end["boss"][:24]
        zmax = num(end.get("zmax"))
        if zmax is not None:
            m["zmax"] = max(m["zmax"], int(zmax))
        band = end.get("band") if isinstance(end.get("band"), str) and end.get("band") else None
        tac = end.get("tac") if isinstance(end.get("tac"), dict) else {}
        style = tac.get("st") if isinstance(tac.get("st"), str) else None
        row = self.persona(npc, rec, band=band, style=style)
        s = self.situation(m, rec, ctx)
        arm = self.arm_of(m, end, s)
        kills = int(num(end.get("k"), 0) or 0)
        zm = m["zmax"] or None
        u, w = utility(how, kills, zm), weight(how, kills, zm)
        rate = KIND_RATE.get(row["kind"], 1.0)
        prior = prior_values(s, row, self.pulse_of(s, rec, m["first"]))
        if prior.get(arm) is None:
            prior[arm] = prior["stand"]
        r = u - prior[arm]
        self.add_value(npc, s, arm, r, w * rate, gt)
        if row["kind"] == "crow" and row.get("band"):
            self.add_value("band:" + row["band"], s, arm, r, w * rate * BAND_SHARE, gt)
            self.stats["band"] += 1
        secs = num(end.get("secs"))
        self.db.execute("INSERT INTO learn_exp (at, gt, npc, cast_id, kind, band, crowd, place, armed, hp, allies, "
                        "night, boss, zmax, arm, plan, tilt, how, kills, secs, u, w, src) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'own')",
                        (self.clock(), gt, npc, row["cast_id"], row["kind"], row.get("band"), s["crowd"], s["place"],
                         s["armed"], s["hp"], 1 if s["allies"] else 0, s["night"], m.get("boss"), m["zmax"], arm,
                         ",".join(m["plans"][-3:]), m["tilt"], how, kills, secs, u, w * rate))
        hist = ((row["hist"] or "") + ("g" if good(how) else "d" if how == "died" else "b"))[-40:]
        early = row["early"] or ""
        if len(early) < EARLY_N:
            early += hist[-1]
        fights = (row["fights"] or 0) + 1
        deaths = (row["deaths"] or 0) + (1 if how == "died" else 0)
        self.db.execute("UPDATE learn_owner SET fights=?, hist=?, early=?, deaths=?, gt=? WHERE npc=?",
                        (fights, hist, early, deaths, gt, npc))
        rec_ = hist[-RECENT_N:]
        self.db.execute("INSERT INTO learn_curve (npc, cast_id, kind, n, early, recent, deaths, tilt, gt, at) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (npc, row["cast_id"], row["kind"], fights, rate_of(early), rate_of(rec_), deaths, m["tilt"],
                         gt, self.clock()))
        if how in STRONG:
            self.strong_at[npc] = gt
        out = []
        x, y = num(end.get("x"), m.get("x")), num(end.get("y"), m.get("y"))
        if good(how) and how != "fled":
            self.uncursed(npc, x, y, gt)          # its own good night there beats the story it heard
        story = {"about": npc, "name": row["name"] or (rec or {}).get("name") or npc, "s": s, "arm": arm, "how": how,
                 "u": u, "w": w, "x": x, "y": y}
        seen = set()
        # those who were there saw it (medium)
        for who in sorted(m["allies"]):
            if who.startswith("ZNS_") and who != npc:
                seen.add(who)
                self.learn_from(who, story, "saw", gt, snaps)
        if how in STRONG or (how == "fought" and w == W_CLEAN):
            self.spread(npc, rec, story, seen, gt, snaps)
            if how == "died" and ((rec or {}).get("cast") or row.get("cast_id")):
                self.to_tell[npc] = story          # once it is back it tells its close friends what happened
        self.db.commit()
        if self.on():
            out.extend(self.words(npc, rec, gt, ctx, force=how in STRONG))
            for who in seen:
                out.extend(self.words(who, (snaps or {}).get(who, (None,))[0], gt, ctx))
        return out

    def friends_of(self, npc, rec, close=False):
        rel = (rec or {}).get("rel") or {}
        out = []
        for who, r in rel.items():
            if not (isinstance(who, str) and who.startswith("ZNS_") and isinstance(r, dict)):
                continue
            lk, tr = num(r.get("liking"), 0) or 0, num(r.get("trust"), 0) or 0
            if (lk >= CLOSE_LIKING or tr >= CLOSE_TRUST) if close else (lk >= FRIEND_LIKING or tr >= 40):
                out.append((-lk, who))
        return [w for _, w in sorted(out)]

    def spread(self, npc, rec, story, seen, gt, snaps):
        """Word of a strong moment goes round, weaker by distance: it tells its close friends itself (if it lived),
        the witnesses tell theirs, and its other friends hear it as talk. No hive mind: one hop only."""
        told = set(seen) | {npc}
        n = 0

        def tell(who, src):
            nonlocal n
            if n >= GOSSIP_MAX or who in told or gt - self.heard_at.get(who, -1e18) < GOSSIP_GAP_S:
                return
            told.add(who)
            self.heard_at[who] = gt
            n += 1
            self.learn_from(who, story, src, gt, snaps)

        if story["how"] != "died":
            for who in self.friends_of(npc, rec, close=True):
                tell(who, "told")
        for w in sorted(seen):
            wrec = (snaps or {}).get(w, (None,))[0] if snaps else None
            for who in self.friends_of(w, wrec, close=True):
                tell(who, "told")
        for who in self.friends_of(npc, rec):
            tell(who, "rumour")

    def on_snapshot(self, npc, rec, gt, snaps=None):
        """A cast member back from the dead tells its close friends its own story (once)."""
        story = self.to_tell.get(npc)
        if story is None or not isinstance(rec, dict) or rec.get("alive") is False:
            return []
        del self.to_tell[npc]
        self.heard_at.pop(npc, None)
        for who in self.friends_of(npc, rec, close=True)[:GOSSIP_MAX]:
            if gt - self.heard_at.get(who, -1e18) >= GOSSIP_GAP_S:
                self.heard_at[who] = gt
                self.learn_from(who, story, "told", gt, snaps)
        self.db.commit()
        return []

    @staticmethod
    def uptake(row, rec=None):
        """How much a second-hand lesson moves it: stubborn or proud ones (brave, impatient) shrug it off, cautious or
        anxious ones (timid) take it to heart. Its own fights are never scaled."""
        tr = (rec or {}).get("traits") or {}
        b = num(tr.get("bravery"), num((row or {}).get("bravery"), 50))
        pat = num(tr.get("patience"), 50)
        m = 1.0 + 0.5 * (50 - b) / 50.0 - 0.3 * max(0.0, 40 - pat) / 40.0
        m *= UPTAKE_TYPE.get((rec or {}).get("ptype"), 1.0)
        return clamp(m, UPTAKE_MIN, UPTAKE_MAX)

    def learn_from(self, who, story, src, gt, snaps=None):
        """A weaker lesson from someone else's moment (saw it, was told, heard talk): its own prior, its own table,
        scaled by how far it is from what happened and by its personality. A rumour about a house can turn into a
        superstition (a wrong lesson about the place, not the tactic) that its own experience may later undo."""
        rec = (snaps or {}).get(who, (None,))[0] if snaps else None
        row = self.owner(who)
        if row is None:
            if rec is None:
                return
            row = self.persona(who, rec)
        s, arm = story["s"], story["arm"]
        prior = prior_values(s, row)
        if prior.get(arm) is None:
            return                            # it couldn't do that itself (no gun, nobody with it)
        up = self.uptake(row, rec)
        base = {"saw": SAW, "told": TOLD, "rumour": RUMOUR}[src]
        rate = KIND_RATE.get(row["kind"], 1.0)
        self.add_value(who, s, arm, story["u"] - prior[arm], story["w"] * base * up * rate, gt)
        self.db.execute("INSERT INTO learn_heard (npc, about, about_name, src, key, arm, how, place, crowd, gt) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (who, story["about"], story["name"], src, keys(s)[2],
                                                                arm, story["how"], s["place"], s["crowd"], gt))
        self.stats[src] = self.stats.get(src, 0) + 1
        if src == "rumour" and story["how"] in STRONG and s["place"] not in ("out", "boss") and \
                story.get("x") is not None and story.get("y") is not None and \
                roll(who, story["about"], gt) < SUPERSTITION_P * up:
            self.curse(who, story, gt)

    # ------------------------------------------------------------------ superstitions ("that house is cursed")
    def curse(self, npc, story, gt):
        cx, cy = int(story["x"] // SUPER_CELL), int(story["y"] // SUPER_CELL)
        self.db.execute("INSERT OR REPLACE INTO learn_super (npc, cx, cy, about_name, place, gt) VALUES (?, ?, ?, ?, ?, ?)",
                        (npc, cx, cy, story["name"], story["s"]["place"], gt))
        self.db.execute("DELETE FROM learn_super WHERE npc=? AND rowid NOT IN (SELECT rowid FROM learn_super WHERE "
                        "npc=? ORDER BY gt DESC LIMIT ?)", (npc, npc, SUPER_MAX))
        self.stats["superstition"] = self.stats.get("superstition", 0) + 1

    def cursed(self, npc, x, y):
        if num(x) is None or num(y) is None:
            return None
        r = self.db.execute("SELECT about_name, place FROM learn_super WHERE npc=? AND cx=? AND cy=?",
                            (npc, int(x // SUPER_CELL), int(y // SUPER_CELL))).fetchone()
        return r

    def uncursed(self, npc, x, y, gt):
        r = self.cursed(npc, x, y)
        if r is None:
            return False
        self.db.execute("DELETE FROM learn_super WHERE npc=? AND cx=? AND cy=?",
                        (npc, int(x // SUPER_CELL), int(y // SUPER_CELL)))
        self.db.execute("INSERT INTO learn_heard (npc, about, about_name, src, key, arm, how, place, crowd, gt) "
                        "VALUES (?, ?, ?, 'corrected', NULL, NULL, NULL, ?, NULL, ?)", (npc, npc, r[0], r[1], gt))
        self.stats["corrected"] = self.stats.get("corrected", 0) + 1
        return True

    def on_death(self, npc, rec, gt, snaps=None, ctx=None, text=None):
        """Its own death. In the middle of a danger moment: the moment ends as died (the strongest lesson, for those
        who saw or hear of it, and for a cast member itself). Then a cast member keeps what it knows (Nin: skills reset,
        knowledge stays); anyone else's is gone (a Crow's band keeps the squad's). Returns what to send."""
        out = []
        if npc in self.moments:
            out = self.on_end(npc, {"how": "died"}, rec, gt, snaps, ctx)
        row = self.owner(npc)
        cast = (rec or {}).get("cast") or (row or {}).get("cast_id")
        if cast:
            self.stats["kept"] += 1
            log.info("%s (cast %s) died: it keeps what it learned", npc, cast)
        elif row is not None:
            self.db.execute("DELETE FROM learn_value WHERE owner=?", (npc,))
            self.db.execute("UPDATE learn_owner SET hist='', early='', fights=0 WHERE npc=?", (npc,))
            self.db.commit()
            self.stats["wiped"] += 1
        self.sent.pop(npc, None)
        return [o for o in out if o[0] != npc] if not cast else out

    def forget(self, npc):
        self.moments.pop(npc, None)

    # ------------------------------------------------------------------ explain
    def lessons(self, npc, n=3):
        """Its top lessons: [(strength, key, line)], strongest first."""
        row = self.owner(npc)
        if row is None:
            return []
        owners = dict(self.owners_of(row))
        acc = {}
        for o, k, a, nn, sm in self.db.execute(
                "SELECT owner, key, arm, n, s FROM learn_value WHERE owner IN (%s)" % ",".join("?" * len(owners)),
                tuple(owners)):
            e = acc.setdefault((k, a), [0.0, 0.0])
            e[0] += owners[o] * nn
            e[1] += owners[o] * sm
        cands = []
        for (k, a), (nn, sm) in acc.items():
            if nn < LESSON_MIN_N:
                continue
            dv = sm / (PRIOR_N + nn)          # shrunk toward no change
            if abs(dv) < LESSON_MIN_D:
                continue
            line = lesson_line(k, a, dv)
            if line:
                # the specific lesson first ("not in kitchens"), the general one ("I pick my fights") last
                cands.append((abs(dv) * LEVEL_SAY[k.count("|")], k + ":" + a, line))
        heard = self.db.execute("SELECT about_name, how, place, arm, src FROM learn_heard WHERE npc=? AND (how IN "
                                "('died','downed','bitten') OR src='corrected') ORDER BY gt DESC, id DESC LIMIT 1",
                                (npc,)).fetchone()
        if heard is not None:
            line = heard_line(*heard)
            if line:
                cands.append((0.2, "heard:" + str(heard[0]), line))
        sup = self.db.execute("SELECT about_name FROM learn_super WHERE npc=? ORDER BY gt DESC LIMIT 1",
                              (npc,)).fetchone()
        if sup is not None:
            cands.append((0.3, "cursed:" + str(sup[0]), superstition_line(sup[0])))
        cands.sort(key=lambda c: -c[0])
        out, seen = [], set()
        for c in cands:
            if c[2] not in seen:
                seen.add(c[2])
                out.append(c)
            if len(out) >= n:
                break
        return out

    def report(self, npc):
        """For /npclearn and the hand-over: fights, win rate early and lately, deaths, top lessons."""
        row = self.owner(npc)
        if row is None:
            return None
        return {"npc": npc, "name": row["name"], "cast": row["cast_id"], "kind": row["kind"], "band": row["band"],
                "fights": row["fights"] or 0, "w0": rate_of(row["early"]), "w1": rate_of((row["hist"] or "")[-RECENT_N:]),
                "deaths": row["deaths"] or 0, "lessons": [c[2] for c in self.lessons(npc)]}

    def words(self, npc, rec, gt, ctx=None, force=False):
        """The `learn` call (and the top lesson as a fact) when something changed and it's time."""
        if not self.on() or not isinstance(npc, str) or not npc.startswith("ZNS_"):
            return []
        last = self.sent.get(npc)
        gap = STRONG_GAP_S if force else SEND_GAP_S
        if last is not None and gt - last[0] < gap:
            return []
        rep = self.report(npc)
        if rep is None or (not rep["lessons"] and rep["fights"] < 3):
            return []
        sig = "|".join(rep["lessons"]) + "|%d|%s" % (rep["fights"] // 5, rep["w1"])
        if last is not None and last[1] == sig:
            return []
        self.sent[npc] = (gt, sig)
        args = {"v": 1, "n": rep["fights"], "d": rep["deaths"]}
        if rep["w0"] is not None:
            args["w0"] = int(round(100 * rep["w0"]))
        if rep["w1"] is not None:
            args["w1"] = int(round(100 * rep["w1"]))
        for i, line in enumerate(rep["lessons"][:3]):
            args["say" if i == 0 else "l%d" % (i + 1)] = line[:120]
        out = [(npc, "call", args)]
        if rep["lessons"]:
            top = self.lessons(npc, 1)[0]
            out.append((npc, "fact", ("lesson", top[2], "lesson:" + top[1])))
            said = self.said.get(npc)
            if said is None or (said[1] != top[2] and gt - said[0] >= SAY_GAP_S):
                # a new top lesson: it says it out loud once (the Brain's `say` line, when its body is near)
                self.said[npc] = (gt, top[2])
                out.append((npc, "say", top[2]))
        self.stats["calls"] += 1
        return out

    def describe(self):
        n = self.db.execute("SELECT count(*) FROM learn_exp").fetchone()[0]
        o = self.db.execute("SELECT count(*) FROM learn_owner").fetchone()[0]
        return "learning %s: %d moments from %d NPCs, %s" % ("on" if self.on() else "off", n, o, self.stats)


def rate_of(hist):
    if not hist:
        return None
    return sum(1 for c in hist if c == "g") / float(len(hist))


# ------------------------------------------------------------------ the words (plain, no em dashes)
def lesson_line(key, arm, dv):
    """A lesson in its own words, from one value row. dv < 0: that went worse than it thought; > 0: better."""
    parts = key.split("|")
    crowd = parts[0] if len(parts) > 1 else None
    hp = parts[2] if len(parts) > 2 else None
    place = parts[3] if len(parts) > 3 else None
    where = PLACE_WORDS.get(place)
    if arm in ("stand", "shove"):
        if dv < 0:
            if place and place not in ("out", "boss", "room"):
                return "I don't fight in %s anymore." % where
            if place == "boss":
                return "I don't stand and fight that thing. Not again."
            if hp in ("hurt", "low"):
                return "When I'm hurt, I get out. I learned that the hard way."
            if crowd in ("3-4", "5+"):
                return "I don't take on %s at once anymore." % CROWD_WORDS[crowd]
            if crowd == "2":
                return "Two at once is one too many for me."
            if arm == "shove":
                return "Shoving them doesn't work for me. I keep my distance."
            return "I used to stand my ground. I pick my fights now."
        if crowd in ("1", "2"):
            return "I can handle %s on my own now." % ("one" if crowd == "1" else "two")
        if arm == "shove":
            return "Shove first, then swing. It works."
        return "I've learned I can hold my ground."
    if arm == "leave":
        return "Running isn't shameful. It's kept me alive." if dv > 0 else \
            "Running doesn't always work. Sometimes you have to stand."
    if arm == "hold":
        return "Shut the door and hold it. That works for me." if dv > 0 else \
            "Hiding inside nearly got me killed. I don't trust a door anymore."
    if arm == "gun":
        return "When there's a crowd, I use the gun." if dv > 0 else "The gun only brings more of them. I keep it quiet."
    if arm == "group":
        return "I fight better with someone at my back." if dv > 0 else "Bunching up got us hurt. I keep some room."
    return None


def heard_line(name, how, place, arm, src="saw"):
    """A second-hand lesson in its words, by how it came to know (saw / told / rumour / corrected)."""
    first = str(name or "someone").split(" ")[0]
    if src == "corrected":
        return "I used to think that house was cursed. It's just a house."
    what = {"died": "didn't make it", "downed": "got dragged down", "bitten": "got bitten"}.get(how, "got hurt")
    where = {"out": "out in the open", "boss": "against that thing", None: "out there"}.get(place) or \
        ("in a %s" % {"livingroom": "living room", "hall": "hallway"}.get(place, place))
    if arm == "hold":
        where = "holding a house"
    if src == "told":
        return "I was told how %s %s %s. I listened." % (first, what, where)
    if src == "rumour":
        return "They say %s %s %s. I keep that in mind." % (first, what, where)
    return "I saw %s %s %s. I don't forget that." % (first, {"died": "die", "bitten": "get bitten"}.get(how, "go down"),
                                                     where)


def superstition_line(name):
    first = str(name or "someone").split(" ")[0]
    return "That house is cursed. %s never should have gone in there." % first


def roll(*parts):
    """A fixed 0..1 number from its parts (the same story always turns out the same way: no shared dice)."""
    import zlib
    return (zlib.crc32("|".join(str(p) for p in parts).encode("utf-8")) % 100003) / 100003.0


# ------------------------------------------------------------------ research export
def curves_csv(db, out_path):
    import csv
    rows = db.execute("SELECT npc, cast_id, kind, n, early, recent, deaths, tilt, gt FROM learn_curve ORDER BY npc, n")
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["npc", "cast", "kind", "fight", "early_good", "recent_good", "deaths", "tilt", "gt"])
        n = 0
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def main(argv=None):
    import argparse
    import sqlite3
    ap = argparse.ArgumentParser(description="The learning loop's research tables (python -m zns_brain.learning)")
    ap.add_argument("what", choices=("curves", "report"))
    ap.add_argument("db", help="the Brain's memory file (zns_memory_<world>.db)")
    ap.add_argument("--out", default="learn_curves.csv")
    ap.add_argument("--npc")
    a = ap.parse_args(argv)
    db = sqlite3.connect(a.db)
    if a.what == "curves":
        print("%d rows -> %s" % (curves_csv(db, a.out), a.out))
        return
    L = Learning(db)
    ids = [a.npc] if a.npc else [r[0] for r in db.execute("SELECT npc FROM learn_owner ORDER BY fights DESC LIMIT 20")]
    for npc in ids:
        print(L.report(npc))


if __name__ == "__main__":
    main()
