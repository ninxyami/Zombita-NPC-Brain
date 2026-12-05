"""Pulse priors: what 2,368 hours of real players' choices say, weighing the engine's own choices (never replacing
them, never Lua's reflexes in danger). Models: python/zns_brain/models/pulse_*.json, run by pulse_models.py (the
Pulse builder's stdlib-only evaluator; `python -m pulse_analysis.export_models <train folder> --engine
python/zns_brain` writes both). docs/ZOMBITA_PULSE_TRAINING.md "Models for the engine".

    act         the next routine action for this situation (eat, drink, sleep, read, cook, clean...): the engine's
                matching option gets a small bonus (W_ACT x the model's share x how much better than chance it is)
    routine     the same for the everyday needs only (which routine thing)
    routine_now how likely players do a routine thing at a calm moment like this (11-27): well under its base rate,
                EAT / COOK / DRINK / WASH lose a little while that need is mostly met ("not yet", W_NOT)
    fight_hurt  how likely starting a fight here ends hurt within 60 s: lowers a danger plan's courage, a high
                risk turns "fight" into "retreat" (never a fight for a friend, never cornered: Lua decides that)
    fight_end   hold or retreat at a fight's end: a clear "retreat" lowers the courage of a fight plan
    react       what players do when a zombie comes into view (attack, run, back, sneak...): leans the plan's
                courage a little the same way
    search      which room players look into first: a LOOT goes to that room of the building
    loot        which group of things players take (food, water, meds, ammo, weapon, tools, clothing, ...) by
                container, room, building kind and what they carry (11-16, Pulse 1.2.1 takes): a LOOT for food goes
                to the room of the building where players take food most (the search order breaks ties), and the
                mind's choice of building leans to places whose rooms give what it wants (Mind.best_place)

Setting `pulse_priors` (zns_brain.cfg, on by default). No models folder or no evaluator: everything here answers
"no change". Every change a model makes is logged once ("pulse: ZNS_1 LOOT -> EAT (act eat 0.41)").
"""

import json
import logging
import os
import sys
import time
import zlib

from . import planner

log = logging.getLogger("zns_brain.pulse")

HERE = os.path.dirname(os.path.abspath(__file__))


def models_dir():
    """python/zns_brain/models. In the Windows exe (tools/make_engine_exe.py, PyInstaller) the bundled copy in
    sys._MEIPASS/zns_brain/models comes first; run from source (not frozen) this is exactly the folder beside this file."""
    meipass = getattr(sys, "_MEIPASS", None) if getattr(sys, "frozen", False) else None
    if meipass:
        bundled = os.path.join(meipass, "zns_brain", "models")
        if os.path.isdir(bundled):
            return bundled
    return os.path.join(HERE, "models")


MODELS_DIR = models_dir()
W_ACT = 0.25            # the most the act model adds to one option's score (an option's parts are ~0..1.5)
W_RISK = 40             # courage points a high hurt risk takes off a fight plan (the plan's brave is -30..30)
# the hurt risk against the model's own base rate (players got hurt in ~2 % of fight starts): from RISK_FROM x base
# it starts to cost courage, the full W_RISK RISK_SPAN above that; RISK_RETREAT x base (and 0.25 at least) = retreat
RISK_FROM, RISK_SPAN, RISK_RETREAT = 2.5, 0.3, 10
SHARE_CLEAR = 0.6       # a model's share that counts as a clear lean (react)
W_FLEE = 12             # courage points fight_flee moves at most (x its trust)
REACT_MIN_ZN = 2        # the react model only for a zombie this many tiles off or more
DANGER_CALM = 0.5       # the routine model only weighs calm choices (ctx.danger under this)

# act group -> (the engine's option name, the HOBBY / CHORE names that match, or None for any)
ACT_MAP = {
    "eat": ("EAT", None), "drink": ("DRINK", None), "cook": ("COOK", None), "sleep": ("SLEEP", None),
    "rest": ("REST", None), "loot": ("LOOT", None), "clean": ("WASH", None), "groom": ("WASH", None),
    "read": ("HOBBY", ("read", "reading")), "fishing": ("HOBBY", ("fishing",)),
    "exercise": ("HOBBY", ("exercise", "workout")), "farm": ("HOBBY", ("gardening", "farming")),
    "build": ("CHORE", None), "barricade": ("CHORE", None), "repair": ("CHORE", None), "craft": ("CHORE", None),
}
REACT_BRAVE = {"attack": 8, "approach": 5, "turn": 0, "none": 0, "sneak": -5, "back": -8, "run": -10}
# players' needs at decision moments (Pulse 11-13, quantiles at NEED_QS): they eat and drink long before a need gets
# high, so an NPC's need goes onto this scale by rank (priors.json "needs_scale" replaces it when present)
NEED_QS = (0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99)
PLAYER_NEEDS = {"hun": [0.01, 0.05, 0.12, 0.21, 0.30, 0.37, 0.51],
                "thi": [0.01, 0.03, 0.05, 0.08, 0.11, 0.19, 0.40],
                "pan": [0, 0, 0, 0, 14.9, 75.4, 99.8]}

# Pulse's tables (models/priors.json, models/fight_styles.json; docs/ZOMBITA_PULSE_FORMATS.md sections 3 and 6)
W_HOUR = 0.08           # an activity twice as typical at this hour as on average: +0.08 (three times: +0.16, the cap)
W_SEQ = 0.12            # what players do next after the last thing it finished: up to +0.12 x share x 4
FLEE_NEAR = 7           # zombies within 10 tiles where half or more of real players back out of a fight
# option -> Pulse activity names (time_of_day.activity); HOBBY / CHORE by their name; sleep left out (too few sleeps)
HOUR_ACT = {"EAT": "eat", "DRINK": "drink", "COOK": "cook", "LOOT": "loot", "CLEAR_ZOMBIES": "fight",
            "GO_TO": "travel", "VISIT": "travel", "CHORE": "build"}
HOBBY_ACT = {"read": "read", "reading": "read", "gardening": "farm", "farming": "farm"}
# a finished intent -> its group in routines.sequence (what players do next after it)
SEQ_GROUP = {"EAT": "eat", "DRINK": "drink", "COOK": "cook", "SLEEP": "sleep", "WASH": "clean", "CHORE": "build",
             "HUNT": "trapping", "BUTCHER": "corpse"}
HOBBY_SEQ = {"read": "read", "reading": "read", "fishing": "fishing", "gardening": "farm", "farming": "farm"}


# Pulse's activities (models/activities.json, split by recipe) that an NPC option matches. Smithing, ammo making,
# reloading, archery, fletching, tailoring and woodwork have no NPC option (or are modded only): never used.
ACT_FILE = {"COOK": "cooking", "WASH": "cleaning", "EAT": "eat", "DRINK": "drink", "CHORE": "build",
            "BUTCHER": "butchering"}
HOBBY_FILE = {"read": "read", "reading": "read", "fishing": "fishing",
              # build 19: the routine's other hobbies and chores that have a players' activity of their own
              "gardening": "farm", "farming": "farm", "tinkering": "craft"}
CHORE_FILE = {"cleaning": "cleaning", "boarding": "barricade", "plot": "farm"}   # any other chore: "build"
# build 19: how long a hobby or chore lasts, from how long real players keep at that activity (activities.json: the
# seconds of one action x actions per bout, longer when players often go straight on with the same thing), against
# the middle activity's (LEN_REF_BOUTS+ bouts, not modded). Square root, LEN_LO..LEN_HI, as sure as the data; a
# patient NPC keeps at it a little longer. Lua keeps the result within 0.5..2 times its own length (Br.lenFor).
LEN_LO, LEN_HI = 0.6, 1.6
LEN_REF_BOUTS = 300
LEN_CHAIN_MAX = 0.6
LEN_PATIENCE = 0.3       # patience 0 .. 100: x 0.85 .. 1.15
# build 2: going to look (INVESTIGATE offers). Real players walk up to something new 55 % of the time and turn to look
# 36 % (priors.json reactions): the lean is the approach share among the three answers that keep the player near
# (approach, turn, back), against an even split, x W_REACT_GO; plus the NPC's own lean (planner.investigate_lean)
W_REACT_GO = 0.2
REACT_GO_FALLBACK = {"approach": 0.552, "turn": 0.363, "back": 0.047}
MODDED_MAX = 0.5        # an activity mostly made of modded actions (sleep: 89 %, the P4 restore actions) is skipped
# danger by place (models/danger.json): more caution in rooms and map areas where players got hurt more often
W_PLACE = 3             # courage points per "times the average" over 1 (at most 10)
PLACE_FROM = 1.5        # from this many times the average
PLACE_AVOID = 3.0       # a LOOT room this dangerous is not the first one
# the loot model (models/pulse_loot.json): what players take where
LOOT_WANTS = ("food", "water", "meds", "ammo", "weapon")    # what an NPC goes looting for (the model's groups)
W_LOOT_ROOM = 1.0       # first room: the wanted group's share there x the model's trust ...
SEARCH_RANK_W = 0.1     # ... against the search order (0 = first .. 1 = last) x this: the order breaks near-ties
W_LOOT_PLACE = 0.15     # Mind.best_place: at most this much for a building whose rooms give what it wants
LOOT_CONTAINERS = 6     # a room's usual containers (priors.json loot.by_room), mixed by how often players take there
# the LOOT's want (what it takes when it gets there, ZNS_Trade.lootReal): the top groups players take in that building
MAX_WANT = 4            # = protocol.MAX_WANT = ZNS_Bridge B.MAX_WANT
WANT_MIN_SHARE = 0.05   # a group under this share is left out
WANT_NEED_X = 2.0       # the thing it went for (food on a food run) counts this many times
# what it carries, in the snapshot's names (players: items in the main inventory; an NPC: its supplies)
SUPPLY_SIT = (("food", "food"), ("water", "water"), ("meds", "meds"), ("ammo", "ammoN"))
# the routine lean only among things worth doing (engine audit 11-27): the routine model says WHICH routine thing
# players do (eat 0.97 when out of the house, read 0.34 at home) and nothing about WHETHER: its share was added to an
# EAT with hunger at 97 (the 11-24 replay: EAT 0.213 over IDLE 0.05, food eaten on a full stomach). An option that
# fills one need gets the lean x how much of that need is missing: none at FULL_FROM and up, all of it at FULL_TO.
FILLS = {"EAT": "hunger", "COOK": "hunger", "DRINK": "thirst", "WASH": "hygiene"}
FULL_FROM, FULL_TO = 90, 60
# "not yet" (Pulse retrain 11-27, models/pulse_routine_now.json): how likely real players do a routine thing at a calm
# moment like this one rather than something else (no routine act in the next 5 minutes). When that is under the
# model's own base rate, the options that fill a need lose up to W_NOT x the model's trust, scaled by how far below
# (1 - p / base) and by how far that need is already met (none of it below NOT_FROM, all of it from NOT_TO up), so it
# says "not yet" and never argues with a real need. No routine_now file (before 11-27) = no change here.
W_NOT = 0.25
NOT_FROM, NOT_TO = 40, 75


def building_kind(rooms):
    """house, shop, food_service, pharmacy, ... from room names, as the loot model learned it (the evaluator's
    rules, pulse_analysis/places.py); None without the evaluator"""
    try:
        from . import pulse_models
        return pulse_models.building_kind(rooms)
    except (ImportError, AttributeError):
        return None


def file_activity(name, p=None):
    """the activities.json name of an intent (None = none fits)"""
    if name == "HOBBY":
        return HOBBY_FILE.get(str((p or {}).get("name") or "").lower())
    if name == "CHORE":
        return CHORE_FILE.get(str((p or {}).get("name") or "").lower(), ACT_FILE["CHORE"])
    return ACT_FILE.get(name)


def option_is(o, word_):
    """does option o do Pulse's activity `word_` (either file's naming: cook / cooking, clean / cleaning...)?"""
    return word_ is not None and word_ in (group_of(o.name, o.p), file_activity(o.name, o.p), activity_of(o))


def group_of(name, p=None):
    """the routines.sequence group of an intent (None = none fits)"""
    if name == "HOBBY":
        return HOBBY_SEQ.get(str((p or {}).get("name") or "").lower())
    return SEQ_GROUP.get(name)


def activity_of(o):
    """the time_of_day activity an option is (None = none fits)"""
    if o.name == "HOBBY":
        return HOBBY_ACT.get(str((o.p or {}).get("name") or "").lower())
    return HOUR_ACT.get(o.name)


def word(c):
    """'act:eat' -> 'eat' (labels may carry their kind)"""
    c = str(c or "")
    return c.split(":", 1)[1] if ":" in c else c


class Priors:
    def __init__(self, models=None, enabled=True, tables=None):
        self.models = models or {}
        self.tables = tables or {}  # "priors": zns_priors, "styles": zns_fight_styles (plain JSON)
        self.on = bool(enabled) and (bool(self.models) or bool(self.tables))
        self.changed = {}           # what the models changed, counted by kind (the engine's 10-minute log line)
        self.logged = {}            # (kind, npc) -> when its last line was logged
        styles = (((self.tables.get("styles") or {}).get("fight") or {}).get("styles")) or []
        self.styles = [s for s in styles if isinstance(s, dict) and isinstance(s.get("values"), dict) and
                       isinstance(s.get("share"), (int, float)) and s["share"] > 0]
        # the middle style's break-off point, weighted by how many players fight that way (the common style = FLEE_NEAR)
        flees = sorted((s["values"]["flee_at"], s["share"]) for s in self.styles
                       if isinstance(s["values"].get("flee_at"), (int, float)))
        self.flee_mid, acc = None, 0.0
        for fa, share in flees:
            acc += share
            if acc >= sum(sh for _, sh in flees) / 2:
                self.flee_mid = fa
                break

    @staticmethod
    def read_tables(folder):
        out = {}
        for key, name in (("priors", "priors.json"), ("styles", "fight_styles.json"),
                          ("activities", "activities.json"), ("danger", "danger.json")):
            path = os.path.join(folder, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    out[key] = d
            except (OSError, ValueError) as e:
                log.warning("Pulse table %s not read (%s): skipped", name, e)
        return out

    @classmethod
    def load(cls, folder=None, enabled=True):
        """The models and tables next to the engine, or none (priors off) when there are none."""
        if not enabled:
            return cls({}, False)
        folder = folder or MODELS_DIR
        tables = cls.read_tables(folder) if os.path.isdir(folder) else {}
        models = {}
        try:
            from . import pulse_models
            models = pulse_models.load_dir(folder)
        except ImportError:
            log.debug("no pulse_models.py: the Pulse models are off (tables: %s)", sorted(tables) or "none")
        except Exception as e:      # the evaluator should skip bad files itself; never stop the engine for them
            log.warning("Pulse models not loaded (%s)", e)
        if models or tables:
            log.info("Pulse priors on: %s%s", ", ".join("%s (%s)" % (n, cls.describe(m))
                                                         for n, m in sorted(models.items())) or "no models",
                     ("; tables " + ", ".join(sorted(tables))) if tables else "")
        return cls(models, enabled, tables)

    @staticmethod
    def describe(m):
        info = getattr(m, "info", {}) or {}
        t = info.get("trained") or {}
        return "%s h" % t.get("hours") if t.get("hours") else (getattr(m, "kind", None) or "model")

    def weight(self, name):
        """0..1: how much to trust a model: how far its test score beats the dumb guess (balanced accuracy for a
        choice, AUC for a risk; 0.5 when it doesn't say)."""
        m = self.models.get(name)
        if m is None:
            return 0.0
        sc = self.quality(m)

        def num(k):
            v = sc.get(k)
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        # balanced accuracy first: react is trained balanced, its plain accuracy is under "always approach" on purpose
        pairs = ((num("bal"), num("base_bal")), (num("tree_bal"), num("dumb_bal")), (num("acc"), num("base")))
        for got, dumb in pairs:
            if got is not None and dumb is not None and dumb < 1:
                return max(0.0, min(1.0, (got - dumb) / (1 - dumb) * 2))
        auc = num("auc") if num("auc") is not None else num("tree_auc")
        if auc is not None:
            return max(0.0, min(1.0, (auc - 0.5) * 2))
        return 0.5

    @staticmethod
    def quality(m):
        """the model's test numbers: "quality" (the exporter since 11-13), else "score", else the top level"""
        info = getattr(m, "info", {}) or {}
        for k in ("quality", "score"):
            if isinstance(info.get(k), dict):
                return info[k]
        return info

    def base_rate(self, name, default=0.02):
        m = self.models.get(name)
        sc = self.quality(m) if m is not None else {}
        b = sc.get("base_rate")
        return b if isinstance(b, (int, float)) and 0 < b < 1 else default

    LOG_GAP_S = 60          # one line per NPC and kind a minute (a danger plan comes every 2 s); the counts are exact

    def note(self, kind, text, key=None):
        self.changed[kind] = self.changed.get(kind, 0) + 1
        if key is not None:
            now = time.monotonic()
            last = self.logged.get((kind, key))
            if last is not None and now - last < self.LOG_GAP_S:
                return
            self.logged[(kind, key)] = now
        log.info("pulse: %s", text)

    # ------------------------------------------------------------------ the NPC's situation in Pulse's words
    @staticmethod
    def sit(rec, ctx=None, d=None, scale=None):
        """The `sit` snapshot names (docs/ZOMBITA_PULSE_FORMATS.md section 9) from an NPC's record, its question's
        context and (in danger) its danger line. Unknown = left out (the trees know where missing values go)."""
        rec, ctx, d = rec or {}, ctx or {}, d or {}
        needs = rec.get("needs") or {}
        s = {}

        def inv(k):
            v = needs.get(k)
            return None if not isinstance(v, (int, float)) else max(0.0, min(1.0, (100 - v) / 100))
        # an NPC's need (0 = fine .. 1 = the worst) is put on the players' scale by rank: players act long before
        # their needs get high (median thirst 0.05), so an NPC "half thirsty" is a very thirsty player
        # The rank: 1 - (1 - deficit)^2. An NPC's ordinary day (needs 50..90) sits around the players' median; a
        # real need (20 or less) at their 95th percentile and up
        for name, key in (("hun", "hunger"), ("thi", "thirst")):
            v = inv(key)
            if v is not None:
                s[name] = Priors.on_player_scale(name, 1 - (1 - v) ** 2, scale)
        # no fatigue: the Zombita server has the need to sleep off (Nin 11-14), so the models don't take it; NPC
        # tiredness and sleep stay rule-based
        v = inv("safety")
        if v is not None:
            s["pan"] = Priors.on_player_scale("pan", 1 - (1 - v) ** 2, scale)
        hp = d.get("hp", rec.get("hp"))
        if isinstance(hp, (int, float)):
            s["hp"] = hp
        # what it holds: its weapon or "none" (players' data says "none" for empty hands), a gun's rounds or 0
        wpn = rec.get("wpn")
        s["wpn"] = wpn if isinstance(wpn, str) and wpn else "none"
        if isinstance(rec.get("wcond"), (int, float)):
            s["wcond"] = rec["wcond"]
        gun = d.get("armed") == "gun" or isinstance(rec.get("ammo"), (int, float))
        s["rg"] = gun
        ammo = d.get("ammo") if isinstance(d.get("ammo"), (int, float)) else rec.get("ammo")
        s["ammo"] = ammo if isinstance(ammo, (int, float)) else 0
        if isinstance(rec.get("inj"), str):
            s["inj"] = rec["inj"]                                  # none, scratch, bleed, bite (ZNS_Bridge)
        if isinstance(ctx.get("hour"), (int, float)):
            s["hr"] = int(ctx["hour"])
        w = ctx.get("weather") if isinstance(ctx.get("weather"), dict) else {}
        for k in ("rain", "fog", "temp"):
            if isinstance(w.get(k), (int, float)) and not isinstance(w.get(k), bool):
                s[k] = w[k]
        h = rec.get("home")
        if isinstance(d.get("home"), (int, float)):
            s["bdist"] = d["home"]
        elif isinstance(h, dict) and isinstance(h.get("x"), (int, float)) and isinstance(rec.get("x"), (int, float)):
            s["bdist"] = round(((h["x"] - rec["x"]) ** 2 + (h["y"] - rec["y"]) ** 2) ** 0.5)
        if "inside" in d:
            s["out"] = not d["inside"]
        if ctx.get("atHome") is not None:
            s["home"] = bool(ctx["atHome"])
            if ctx["atHome"]:
                s["out"] = False                                   # home is indoors
        if not d and isinstance(ctx.get("danger"), (int, float)) and ctx["danger"] <= 0:
            s["z5"] = s["z10"] = s["z20"] = 0                      # calm: no zombie in sight (zn stays unknown)
        x, y = d.get("x"), d.get("y")
        near = [z for z in (d.get("near") or []) if isinstance(z, dict) and isinstance(z.get("x"), (int, float))]
        if isinstance(x, (int, float)) and isinstance(d.get("z"), (int, float)):
            dist = sorted(((z["x"] - x) ** 2 + (z["y"] - y) ** 2) ** 0.5 for z in near)
            s["z5"] = sum(1 for v in dist if v <= 5)
            s["z10"] = sum(1 for v in dist if v <= 10)
            s["z20"] = d["z"]
            if dist:
                s["zn"] = round(dist[0], 1)
        friends = d.get("friends") or []
        s["np"] = sum(1 for f in friends if isinstance(f, dict) and f.get("player"))
        return {k: v for k, v in s.items() if v is not None}

    @staticmethod
    def on_player_scale(name, rank, scale=None):
        """An NPC need taken as a rank (0..1) -> the players' value at that rank: their quantiles at decision moments,
        linearly between the points (from 0 below the first; up to the last point and on to 1 at the top)."""
        pts = (scale or PLAYER_NEEDS).get(name)
        if not pts:
            return rank
        qs = [(0.0, 0.0)] + list(zip(NEED_QS, pts))
        top = 100.0 if name == "pan" else 1.0
        qs.append((1.0, max(pts[-1], top if rank >= 1 else pts[-1])))
        for (q0, v0), (q1, v1) in zip(qs, qs[1:]):
            if rank <= q1:
                return v0 + (v1 - v0) * ((rank - q0) / (q1 - q0) if q1 > q0 else 0)
        return qs[-1][1]

    def need_scale(self):
        """the players' need quantiles: priors.json "needs_scale" when the analyzer writes it, else PLAYER_NEEDS"""
        ns = (self.tables.get("priors") or {}).get("needs_scale")
        if isinstance(ns, dict):
            out = {k: v for k, v in ns.items() if isinstance(v, list) and len(v) == len(NEED_QS) and
                   all(isinstance(x, (int, float)) for x in v)}
            if out:
                return out
        return PLAYER_NEEDS

    # ------------------------------------------------------------------ the routine (calm choices)
    @staticmethod
    def worth(o, rec):
        """0..1: how much of the routine lean option o may take: 1 unless it fills a need that is (nearly) full."""
        k = FILLS.get(o.name)
        v = ((rec or {}).get("needs") or {}).get(k) if k else None
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return 1.0
        return max(0.0, min(1.0, (FULL_FROM - v) / float(FULL_FROM - FULL_TO)))

    @staticmethod
    def met(o, rec):
        """0..1: how far the need option o fills is already met (NOT_FROM -> 0, NOT_TO and up -> 1); 0 for an option
        that fills no need, or a need not said"""
        k = FILLS.get(o.name)
        v = ((rec or {}).get("needs") or {}).get(k) if k else None
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return 0.0
        return max(0.0, min(1.0, (v - NOT_FROM) / float(NOT_TO - NOT_FROM)))

    def not_now(self, p):
        """0..1: how far under its base rate routine_now's p is (0 at or above the base rate, 1 at p = 0)"""
        if not isinstance(p, (int, float)):
            return 0.0
        base = self.base_rate("routine_now", 0.4)
        return max(0.0, min(1.0, 1 - p / base))

    def routine_sit(self, rec, ctx):
        """the routine model's snapshot: the usual one plus the food and water it carries (its supplies); a model
        without those inputs ignores them"""
        s = self.sit(rec, ctx, None, self.need_scale())
        sup = (rec or {}).get("supplies") or {}
        for key in ("food", "water"):
            v = sup.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                s[key] = v
        return s

    def weigh_options(self, npc, rec, ctx, opts, last=None):
        """Calm options weighed by real players (re-sorted): the act model's choice, how typical each activity is at
        this hour (time_of_day), what players do next after the last thing it finished (`last` = (name, p)).
        Returns (old best, new best)."""
        if not self.on or not opts or (ctx.get("danger") or 0) >= DANGER_CALM:
            return None, None
        before = opts[0]
        why = []
        # Pulse's routine model (the routine groups only: eat, drink, cook, sleep, read, clean, farm, fishing) when it
        # ships, else the act model (every action group, mostly gear for players)
        mname = "routine" if "routine" in self.models else "act"
        if mname in self.models and self.weight(mname) > 0:
            _, shares = self.models[mname].predict(self.routine_sit(rec, ctx))
            w = self.weight(mname)
            for group, share in (shares or {}).items():
                m = ACT_MAP.get(word(group))
                if m is None or share <= 0:
                    continue
                name, which = m
                for o in opts:
                    if o.name == name and (which is None or str((o.p or {}).get("name") or "").lower() in which):
                        g = self.worth(o, rec)
                        if g > 0:
                            o.add("pulse", W_ACT * share * w * g)
            if shares:
                top = max(shares.items(), key=lambda kv: kv[1])
                why.append("%s %s %.2f" % (mname, word(top[0]), top[1]))
        # "not yet" (routine_now, 11-27): players rarely do a routine thing in a moment like this
        nw = self.weight("routine_now")
        if nw > 0:
            p = self.models["routine_now"].prob(self.routine_sit(rec, ctx))
            low = self.not_now(p)
            if low > 0:
                for o in opts:
                    f = self.met(o, rec)
                    if f > 0:
                        o.add("pulse_not", -W_NOT * low * nw * f)
                why.append("now %.2f" % p)
        hour = ctx.get("hour")
        if isinstance(hour, (int, float)):
            used = False
            for o in opts:
                w, sure = self.hour_weight(o, hour)
                if w is not None:
                    lean = sure * max(-W_HOUR, min(2 * W_HOUR, W_HOUR * (w - 1)))
                    o.add("pulse_hour", lean * self.worth(o, rec) if lean > 0 else lean)
                    used = True
            if used:
                why.append("hour %d" % int(hour))
        seq, label, sure = self.next_shares(last)
        if seq:
            for o in opts:
                share = max([sh for w_, sh in seq.items() if option_is(o, w_)] or [0])
                g = self.worth(o, rec)
                if share > 0 and g > 0:
                    o.add("pulse_next", sure * min(W_SEQ, W_SEQ * share * 4) * g)
            why.append("after %s" % label)
        # where players got hurt more often (danger.json): a run there costs a little
        for o in opts:
            if o.name == "LOOT" and isinstance((o.p or {}).get("x"), (int, float)):
                m = self.area_mult(o.p["x"], o.p["y"])
                if m >= PLACE_FROM:
                    o.add("pulse_place", -min(0.15, 0.03 * (m - 1)))
                    why.append("area %.1fx" % m)
        # build 2: going to look, by how often real players walk up to something new and by this NPC's nature
        go = self.react_go_lean()
        for o in opts:
            if o.name == "INVESTIGATE":
                o.add("pulse_react", go + planner.investigate_lean(rec, ctx))
        # build 19: a hobby or chore lasts as long as real players keep at that kind of thing
        for o in opts:
            if o.name in ("HOBBY", "CHORE") and isinstance(o.p, dict):
                s = self.bout_seconds(o.name, o.p, rec)
                if s is not None:
                    o.p["seconds"] = s
        opts.sort(key=lambda o: -o.score)
        after = opts[0]
        if after is not before:
            self.note("act", "%s %s -> %s (%s)" % (npc, before.name, after.name, ", ".join(why)))
        return before, after

    # ------------------------------------------------------------------ reactions (build 2: going to look)
    def react_shares(self):
        """{approach, turn, back}: how real players answer something new (priors.json reactions.acts), the shipped
        numbers when the table is missing"""
        acts = (((self.tables.get("priors") or {}).get("reactions") or {}).get("acts")) or {}
        out = {}
        for k in ("approach", "turn", "back"):
            v = (acts.get(k) or {}).get("share") if isinstance(acts.get(k), dict) else None
            out[k] = v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
        if any(v is None for v in out.values()):
            return dict(REACT_GO_FALLBACK)
        return out

    def react_go_lean(self):
        """+/- W_REACT_GO: how much more than half of the near answers is "walk up to it" (+0.02 for 0.55/0.36/0.05)"""
        s = self.react_shares()
        total = sum(s.values())
        if total <= 0:
            return 0.0
        return W_REACT_GO * (s["approach"] / total - 0.5)

    def investigate_rooms(self, names):
        """the rooms of a building in the order real players look into them (the search model), or None"""
        if "search" not in self.models or not names:
            return None
        return list(self.models["search"].order_rooms(list(names)))

    # ------------------------------------------------------------------ bout lengths (build 19)
    def stretch(self, e):
        """real seconds a player keeps at one activity entry: one action x actions per bout, / (1 - going straight
        on with the same), or None"""
        each, n = e.get("seconds_each"), e.get("bout_actions")
        if not isinstance(each, (int, float)) or isinstance(each, bool) or each <= 0:
            return None
        n = n if isinstance(n, (int, float)) and not isinstance(n, bool) and n >= 1 else 1
        same = 0.0
        for row in e.get("after") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 3 and row[0] == e.get("_name"):
                same = row[2] if isinstance(row[2], (int, float)) else 0.0
        return each * n / (1 - max(0.0, min(LEN_CHAIN_MAX, same)))

    def len_ref(self):
        """the middle stretch over every activity with LEN_REF_BOUTS+ bouts and mostly vanilla actions (cached)"""
        if getattr(self, "_len_ref", None) is None:
            acts = (self.tables.get("activities") or {}).get("activities") or {}
            vals = []
            for name, e in acts.items():
                if isinstance(e, dict) and (e.get("bouts") or 0) >= LEN_REF_BOUTS and \
                        (e.get("modded_share") or 0) <= MODDED_MAX:
                    s = self.stretch(dict(e, _name=name))
                    if s is not None:
                        vals.append(s)
            vals.sort()
            self._len_ref = vals[len(vals) // 2] if vals else 0.0
        return self._len_ref

    def bout_seconds(self, name, p, rec=None):
        """how long (real seconds) this HOBBY or CHORE should last: the routine's own length x how long players keep
        at it against the middle activity, as sure as the data, x the NPC's patience. None = Lua's own length."""
        base = planner.routine_seconds(name, p)
        if base is None:
            return None
        mult = 1.0
        act = file_activity(name, p)
        e, sure = self.activity(act)
        ref = self.len_ref()
        s = self.stretch(dict(e, _name=act)) if e else None
        if s is not None and ref > 0 and sure > 0:
            m = max(LEN_LO, min(LEN_HI, (s / ref) ** 0.5))
            mult = 1 + (m - 1) * sure
        pat = (((rec or {}).get("traits") or {}).get("patience"))
        if isinstance(pat, (int, float)) and not isinstance(pat, bool):
            mult *= 1 - LEN_PATIENCE / 2 + LEN_PATIENCE * max(0, min(100, pat)) / 100
        return int(round(max(planner.LEN_MIN, min(planner.LEN_MAX, mult)) * base))

    def activity(self, name):
        """activities.json's entry for an activity, and how much its data counts (0..1: bouts against Pulse's own
        "enough"); None for an unknown or mostly modded one."""
        act = self.tables.get("activities") or {}
        e = (act.get("activities") or {}).get(name) if name else None
        if not isinstance(e, dict) or (e.get("modded_share") or 0) > MODDED_MAX:
            return None, 0.0
        enough = ((act.get("rules") or {}).get("enough") or {}).get("bouts") or 300
        return e, max(0.0, min(1.0, (e.get("bouts") or 0) / float(enough)))

    def hour_weight(self, o, hour):
        """(how typical option o's activity is at this hour, how sure): the activity file first (split by recipe,
        newer), else time_of_day. (None, 0) when neither knows it."""
        e, sure = self.activity(file_activity(o.name, o.p))
        hours = e.get("hours") if e else None
        if isinstance(hours, list) and len(hours) == 24 and sum(hours) and sure > 0:
            return hours[int(hour) % 24] * 24.0 / sum(hours), sure
        w = self.activity_weight(activity_of(o), hour)
        return (w, 1.0) if w is not None else (None, 0.0)

    def activity_weight(self, activity, hour):
        """How typical an activity is at this game hour, about 1.0 on average (Pulse's priors.activity_weight);
        None when the table doesn't have it."""
        dist = (((self.tables.get("priors") or {}).get("time_of_day") or {}).get("activity") or {}).get(activity)
        if activity is None or not isinstance(dist, list) or len(dist) != 24 or not sum(dist):
            return None
        return dist[int(hour) % 24] * 24.0 / sum(dist)

    def next_shares(self, last):
        """({activity: share}, its name, how sure) of what players do next after `last` = (intent name, p): the
        activity file's "after" first, else routines.sequence; (None, None, 0) when neither knows it."""
        if not last:
            return None, None, 0.0
        name = file_activity(*last)
        e, sure = self.activity(name)
        after = e.get("after") if e else None
        if isinstance(after, list) and after and sure > 0:
            out = {}
            for row in after:
                if isinstance(row, (list, tuple)) and len(row) >= 3 and isinstance(row[2], (int, float)):
                    out[str(row[0])] = row[2]
            if out:
                return out, name, sure
        g = group_of(*last)
        seq = ((self.tables.get("priors") or {}).get("routines") or {}).get("sequence") or {}
        nxt = seq.get(g) if g else None
        return (nxt, g, 1.0) if isinstance(nxt, dict) and nxt else (None, None, 0.0)

    # ------------------------------------------------------------------ danger by place (danger.json)
    def place_table(self, key):
        rows = (self.tables.get("danger") or {}).get(key) or []
        return {str(r.get("where")): r.get("vs_average") for r in rows
                if isinstance(r, dict) and isinstance(r.get("vs_average"), (int, float))}

    def room_mult(self, room):
        """how much more often players got hurt in this kind of room than on average (None = not known)"""
        if not isinstance(room, str) or not room:
            return None
        if getattr(self, "_rooms", None) is None:
            self._rooms = self.place_table("rooms")
        return self._rooms.get(room)

    def area_mult(self, x, y):
        """the same for the map area (300 x 300 tiles) around (x, y)"""
        if getattr(self, "_areas", None) is None:
            self._areas = self.place_table("areas")
            self._area = (self.tables.get("danger") or {}).get("area_size_tiles") or 300
        a = self._area
        return self._areas.get("%d,%d" % (int(x // a) * a, int(y // a) * a)) or 1.0

    # ------------------------------------------------------------------ fight styles (one per NPC, for life)
    def style_of(self, npc, rec=None):
        """This NPC's fight style: the one its body fights with (rec.fws from ZNS_Footwork, C4: by personality,
        else by id), else picked from its id, weighted by how many players fight that way (the same NPC always gets
        the same one; the mix matches real players). None without the styles table."""
        if not self.styles:
            return None
        fws = (rec or {}).get("fws")
        if isinstance(fws, int) and not isinstance(fws, bool):
            for s in self.styles:
                if s.get("id") == fws:
                    return s
        r = (zlib.crc32(str(npc).encode("utf-8")) % 1000003) / 1000003.0
        total = sum(s["share"] for s in self.styles)
        acc = 0.0
        for s in self.styles:
            acc += s["share"] / total
            if r < acc:
                return s
        return self.styles[-1]

    def flee_near(self, style):
        """zombies within 10 tiles where this style backs out: players' FLEE_NEAR, shifted by the style's flee_at
        against the middle style's (0.75x .. 1.5x)"""
        base = ((((self.tables.get("priors") or {}).get("fight") or {}).get("flee_threshold") or {})
                .get("zombies_near")) or FLEE_NEAR
        fa = (style or {}).get("values", {}).get("flee_at")
        if not isinstance(fa, (int, float)) or not self.flee_mid:
            return base
        return base * max(0.75, min(1.5, fa / self.flee_mid))

    # ------------------------------------------------------------------ danger plans
    def weigh_plan(self, npc, plan, f, rec, d):
        """A danger plan from RulesPolicy, weighed by the fight models. Lua's reflexes still win in the game."""
        if not self.on or plan is None:
            return plan
        sit = self.sit(rec, None, d, self.need_scale())
        old_mode, old_brave = plan.get("mode"), plan.get("brave", 0)
        brave = old_brave
        why = []
        if plan.get("mode") == "fight" and "fight_hurt" in self.models:
            risk = self.models["fight_hurt"].prob(sit)
            w = self.weight("fight_hurt")
            base = self.base_rate("fight_hurt")
            start = RISK_FROM * base
            if risk > start:
                brave -= int(round(W_RISK * min(1.0, (risk - start) / RISK_SPAN) * w))
                why.append("hurt risk %.2f (players %.2f)" % (risk, base))
            if risk >= max(0.25, RISK_RETREAT * base) and w > 0 and plan.get("help") is None:
                plan["mode"], plan["why"] = "retreat", "danger_crowd"
                plan.pop("target", None)
                plan.pop("guard", None)
                if f.get("refuge") is not None:
                    plan["to"] = f["refuge"]
                plan["ttl"] = 6
        # will players back out of a fight started like this (fight_flee, from the fight's START; Pulse 11-13: use it,
        # not fight_end, whose end-of-fight snapshot comes after any retreat): above their base rate less courage,
        # below it more, by how much the model is worth (AUC 0.615: a few points at most)
        if plan.get("mode") == "fight" and "fight_flee" in self.models:
            p = self.models["fight_flee"].prob(sit)
            base = self.base_rate("fight_flee", 0.63)
            lean = int(round(W_FLEE * self.weight("fight_flee") * max(-1.0, min(1.0, (base - p) / 0.4))))
            if lean:
                brave += lean
                why.append("players back out %.2f (usually %.2f)" % (p, base))
        # what players do when a zombie comes into view: learned at 5-30 tiles, so only for one 2+ tiles off (closer
        # than that it is the fight's business)
        if "react" in self.models and not f.get("fighting") and (sit.get("zn") or 0) >= REACT_MIN_ZN:
            top, shares = self.models["react"].predict(sit)
            if top is not None and (shares or {}).get(top, 0) >= SHARE_CLEAR:
                lean = REACT_BRAVE.get(word(top), 0)
                if lean:
                    brave += int(round(lean * self.weight("react")))
                    why.append("players %s %.2f" % (word(top), shares[top]))
        # its fight style (for life): where it backs out, whether it steps back after a swing; the id goes to Lua
        style = self.style_of(npc, rec)
        if style is not None:
            plan["style"] = style.get("id")
            near10 = sit.get("z10")
            if plan.get("mode") == "fight" and plan.get("help") is None and isinstance(near10, (int, float)) and \
                    near10 >= self.flee_near(style):
                plan["mode"], plan["why"] = "retreat", "danger_crowd"
                plan.pop("target", None)
                plan.pop("guard", None)
                if f.get("refuge") is not None:
                    plan["to"] = f["refuge"]
                plan["ttl"] = 6
                why.append("%s backs out at %.1f" % (style.get("name") or "its style", self.flee_near(style)))
            zb = (style.get("z") or {}).get("backoff")
            if isinstance(zb, (int, float)):
                lean = -int(round(4 * max(-1.5, min(1.5, zb))))
                if lean:
                    brave += lean
                    why.append("%s %+d" % (style.get("name") or "style", lean))
        # where it is: rooms and map areas where players got hurt more often (garages 5.8x): more caution
        m_room = self.room_mult(d.get("room")) if d else None
        m_area = self.area_mult(d["x"], d["y"]) if d and isinstance(d.get("x"), (int, float)) else 1.0
        m = max(m_room or 1.0, m_area)
        if m >= PLACE_FROM and plan.get("help") is None:
            brave -= min(10, int(round(W_PLACE * (m - 1))))
            why.append("%s %.1fx" % (d.get("room") if (m_room or 0) >= m_area else "this area", m))
        plan["brave"] = max(-30, min(30, brave))
        if plan.get("mode") != old_mode or plan["brave"] != old_brave:
            plan["src"] = "pulse"
            self.note("danger", "%s %s/%+d -> %s/%+d (%s)" % (npc, old_mode, old_brave, plan["mode"], plan["brave"],
                                                              ", ".join(why) or "models"), key=npc)
        return plan

    # ------------------------------------------------------------------ loot (what players take where)
    def loot_sit(self, rec, ctx=None):
        """the snapshot for the loot model: the usual one plus what it carries (its supplies)"""
        rec = rec or {}
        s = self.sit(rec, ctx, None, self.need_scale())
        sup = rec.get("supplies") or {}
        for key, name in SUPPLY_SIT:
            v = sup.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                s[name] = v
        return s

    def room_containers(self, room):
        """[(container type, weight)]: the containers players take from most in this kind of room: the loot model's
        own table (takes away from their base, 11-16), else priors.json's (every take)"""
        m = self.models.get("loot")
        own = ((getattr(m, "info", None) or {}).get("room_containers") or {}).get(room)
        if isinstance(own, list):
            cs = [(c, v) for c, v in (tuple(x) for x in own if isinstance(x, (list, tuple)) and len(x) == 2)
                  if isinstance(c, str) and isinstance(v, (int, float)) and v > 0]
        else:
            by = (((self.tables.get("priors") or {}).get("loot") or {}).get("by_room") or {}).get(room) or {}
            cs = [(c, v) for c, v in (by.get("containers") or {}).items() if isinstance(v, (int, float)) and v > 0]
        cs.sort(key=lambda kv: -kv[1])
        cs = cs[:LOOT_CONTAINERS]
        tot = sum(v for _, v in cs)
        return [(c, v / tot) for c, v in cs] if tot > 0 else []

    def loot_shares(self, room, bkind=None, sit=None, src=None):
        """{group: share} of what players take in this room (from container `src`, else mixed over the room's usual
        containers); {} without the loot model"""
        m = self.models.get("loot")
        if m is None or not room:
            return {}
        base = dict(sit or {})
        base.update(r=room, sk="world", out=False)
        if bkind:
            base["bkind"] = bkind
        out = {}
        for c, w in ([(src, 1.0)] if src else (self.room_containers(room) or [(None, 1.0)])):
            f = dict(base, src=c) if c else base
            _, shares = m.predict(f)
            for k, v in (shares or {}).items():
                out[word(k)] = out.get(word(k), 0.0) + w * v
        return out

    def room_shares(self, room, bkind=None):
        """loot_shares for a typical player (no snapshot), kept: the same for every NPC"""
        cache = self.__dict__.setdefault("_room_shares", {})
        key = (room, bkind)
        if key not in cache:
            if len(cache) > 4000:
                cache.clear()
            cache[key] = self.loot_shares(room, bkind)
        return cache[key]

    def loot_base(self, want):
        """players' usual share of a group (the model's prior), or None"""
        m = self.models.get("loot")
        pr = getattr(m, "prior", None) or []
        cls = [word(c) for c in getattr(m, "classes", None) or []]
        return pr[cls.index(want)] if want in cls and len(pr) == len(cls) else None

    def place_loot(self, want, kinds):
        """Mind.best_place's lean (-W_LOOT_PLACE..+W_LOOT_PLACE) x the model's trust: the best of a building's rooms
        for `want`, from players' usual share of it (0) to always (+1) or never (-1): a grocery (food 0.93) counts
        more than a house kitchen (0.57). 0 without the model or for a want it doesn't know."""
        if not self.on or want not in LOOT_WANTS or "loot" not in self.models or not kinds:
            return 0.0
        base = self.loot_base(want)
        w = self.weight("loot")
        if not base or w <= 0:
            return 0.0
        bk = building_kind(kinds)
        best = max(self.room_shares(k, bk).get(want, 0.0) for k in kinds)
        lean = (best - base) / (1.0 - base) if best >= base else (best - base) / base
        return W_LOOT_PLACE * w * max(-1.0, min(1.0, lean))

    def loot_want(self, rooms, want=None, rec=None, ctx=None):
        """What it takes when the LOOT ends (the LOOT intent's p.want; ZNS_Trade.lootReal ranks the things it finds
        by it, ZNS_LootWantData maps item categories to these groups): what players take in this building's rooms
        for this NPC's snapshot, the thing it went for counting WANT_NEED_X more. {group: 0..1}, the top MAX_WANT
        from WANT_MIN_SHARE up, or None (no model, no rooms: Lua's own rules)."""
        m = self.models.get("loot")
        names = [r["n"] if isinstance(r, dict) else r for r in rooms or []]
        names = [n for n in names if isinstance(n, str) and n]
        if not self.on or m is None or not names or self.weight("loot") <= 0:
            return None
        sit = self.loot_sit(rec, ctx)
        bk = building_kind(names)
        tot = {}
        for n in names:
            for k, v in self.loot_shares(n, bk, sit).items():
                tot[k] = tot.get(k, 0.0) + v / len(names)
        if want in tot:
            tot[want] *= WANT_NEED_X
        s = sum(tot.values())
        if s <= 0:
            return None
        # shares of everything players take there; "other" (no group of its own) is then left out, not shared out
        tot.pop("other", None)
        top = sorted(((k, v / s) for k, v in tot.items()), key=lambda kv: -kv[1])[:MAX_WANT]
        out = {k: round(v, 2) for k, v in top if v >= WANT_MIN_SHARE}
        return out or None

    @staticmethod
    def want_of(rec):
        """what a LOOT with no reason of its own (the planner's nearest building) is for: what it is out of"""
        sup = (rec or {}).get("supplies") or {}
        for k in ("food", "water"):
            if isinstance(sup.get(k), (int, float)) and sup[k] <= 0:
                return k
        return None

    # ------------------------------------------------------------------ search order
    def first_room(self, npc, rooms, want=None, rec=None, ctx=None):
        """The room to loot first, of these [{n, x, y, z}], or None: players' search order; looking for `want`
        (food, water, meds, ammo, weapon) with the loot model, the room where players take that most."""
        if not self.on or not rooms:
            return None
        names = [r["n"] for r in rooms]
        has_search = "search" in self.models
        if has_search:
            names = self.models["search"].order_rooms(names)
        loot_on = want in LOOT_WANTS and "loot" in self.models and self.weight("loot") > 0
        if not names or not (has_search or loot_on):
            return None
        why = None
        if loot_on and len(names) > 1:
            sit = self.loot_sit(rec, ctx)
            bk = building_kind(names)
            trust = self.weight("loot")
            share = {n: self.loot_shares(n, bk, sit).get(want, 0.0) for n in names}
            rank = {n: i / float(len(names) - 1) for i, n in enumerate(names)}
            by_loot = sorted(names, key=lambda n: -(W_LOOT_ROOM * trust * share[n] - SEARCH_RANK_W * rank[n]))
            if by_loot[0] != names[0]:
                why = "%s LOOT for %s: the %s (players take %s there %.2f, the %s %.2f)" % (
                    npc, want, by_loot[0], want, share[by_loot[0]], names[0], share[names[0]])
            names = by_loot
        # that room, unless players got hurt there far more often (danger.json: a garage): the next one
        first = next((n for n in names if (self.room_mult(n) or 1.0) < PLACE_AVOID), names[0])
        if first != names[0]:
            self.note("search", "%s skips the %s first (players got hurt there %.1fx): the %s" % (
                npc, names[0], self.room_mult(names[0]), first), key=npc)
        elif why:
            self.note("loot", why, key=npc)
        return next((r for r in rooms if r["n"] == first), None)
