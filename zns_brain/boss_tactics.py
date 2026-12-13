"""Boss tactics (lane PULSEBOSS 12-12): what works against each of Zombita's bosses, for hostile NPC squads.

Nin 12-12: friendly NPCs never stand a chance against a boss and always flee (the boss-reactions lane), BUT hostile NPCs
and Crows can "figure things out", learning from how players fight the bosses. Pulse records boss fights on the server
(pulse/.../ZPulse_Boss.lua: `boss`, `bossFlee`, `bossPath`, `bossCharge` lines); `python -m pulse_analysis.bosses`
turns them, plus the boss lines of SoUP's own server logs, into models/boss_tactics.json; crows.py asks this module
whether a squad may take a boss on, how, and when to give it up.

Boss fights are rare, so the model starts from PRIOR: a hand-written table from each boss's own design (Zombita's
boss code read 12-12: hp, per-hit caps, fire, cars, doors, charges, fog, spit, screams, horde). Real fights replace it
cell by cell as they come in (blend: weight K / (K + n) on the prior, n / (K + n) on the data):
  - win odds per kind x group size (1, 2-3, 4+) x gear (melee, gun, mixed): K_CELL = 6 fights;
  - what each tactic does to the odds (a multiplier: range, kite, fire, car, doors, scatter, melee): K_TACTIC = 20;
  - the distance winners kept, the hp at which players back off: K_KEEP = 10.
Trust (docs/LANE_PULSEBOSS_2026-12-12.md "When to trust it"): a kind is trusted at TRUST_KIND = 30 resolved fights
(a win or a loss, not a body lost to the game's cull), a cell at TRUST_CELL = 8. Until then the prior carries most of
the weight and the squad is careful: an untrusted cell needs CAREFUL_P (0.6) win odds instead of ENGAGE_P (0.5).

Never easier: nothing here touches a boss. A squad that engages hurts it only through Zombita's own boss damage (the
Lua side, ZNS_CrowBoss.lua, ZombitaBoss.npcHit); the boss keeps all of its own rules. Pure stdlib, no I/O beyond
reading one JSON file.
"""
import json
import logging
import math
import os

log = logging.getLogger("zns_brain.boss_tactics")

FORMAT = "zns_boss_tactics"
VERSION = 1
FILE = "boss_tactics.json"

K_CELL = 6.0
K_TACTIC = 20.0
K_KEEP = 10.0
TRUST_KIND = 30
TRUST_CELL = 8
ENGAGE_P = 0.5            # a trusted cell: take the boss on at these odds or better
CAREFUL_P = 0.6           # an untrusted cell
WITHDRAW_P = 0.3          # odds (after losses) under this: give it up
STALL_S = 60              # this long with the boss's hp down less than STALL_DROP: the fight isn't going anywhere
STALL_DROP = 0.1
LOST_SHARE = 1 / 3.0      # a third of the squad down while the boss has over half its hp: give it up

BUCKETS = ("1", "2-3", "4+")
GEARS = ("melee", "gun", "mixed")
TACTICS = ("range", "kite", "fire", "car", "doors", "scatter", "melee")
KINDS = ("bride", "halfbie", "hazmat", "patient", "screamer", "witch", "tank", "beast")


def bucket(n):
    n = int(n)
    return "1" if n <= 1 else ("2-3" if n <= 3 else "4+")


def gear_of(guns, melee):
    """A group's gear from how many fought with a gun (or bow) and how many up close."""
    if guns > 0 and melee > 0:
        return "mixed"
    return "gun" if guns > 0 else "melee"


def _cells(melee, gun, mixed):
    """{bucket: {gear: p}} from three (1, 2-3, 4+) rows"""
    out = {}
    for i, b in enumerate(BUCKETS):
        out[b] = {"melee": melee[i], "gun": gun[i], "mixed": mixed[i]}
    return out


# ------------------------------------------------------------------------------------------------- the prior
# From Zombita's boss code (read-only, 12-12; numbers are its defaults). Tactic multipliers: > 1 helps, < 1 hurts.
# "keep": tiles the winners keep (gun, melee). "backoff": the player hp (0..100) where people back off.
PRIOR = {
    "bride": {
        "why": "220 hp; a gunshot counts at most 4, melee up to 25 (x1.25 staggered); fire burns 6 hp a second and she "
               "can die burned; a sprinter (1.15, faster on a marked player): hard to outrun; strike +14 with a bleed; a "
               "ground pound (radius 2) when she gets up; breaks doors and fences in 3 strikes; strips a car's tires in "
               "a raid",
        "win": _cells(melee=(0.25, 0.55, 0.8), gun=(0.15, 0.4, 0.65), mixed=(0.25, 0.6, 0.85)),
        "tactics": {"range": 0.85, "kite": 0.8, "fire": 1.6, "car": 1.0, "doors": 0.9, "scatter": 1.15, "melee": 1.25},
        "keep": {"gun": 9.0, "melee": 2.0}, "backoff": 45.0,
        "fire_immune": False, "charges": False, "danger_r": 2.5,
    },
    "halfbie": {
        "why": "330 hp; melee up to 20, a gunshot 4; a grab (reach 1.1, holds 5 s, 10% health) that 2 hits from someone "
               "else break: a group answers it; vaults and climbs fences and windows, opens doors; ignores a player in "
               "a car; fire 4 hp a second",
        "win": _cells(melee=(0.15, 0.5, 0.75), gun=(0.1, 0.35, 0.6), mixed=(0.15, 0.55, 0.8)),
        "tactics": {"range": 0.9, "kite": 0.9, "fire": 1.3, "car": 1.4, "doors": 0.6, "scatter": 1.0, "melee": 1.1},
        "keep": {"gun": 8.0, "melee": 2.0}, "backoff": 50.0,
        "fire_immune": False, "charges": False, "danger_r": 1.5,
    },
    "hazmat": {
        "why": "180 hp, takes 75%; a gunshot counts up to 8; toxic fog round him (radius 6, worst inside 2.5; a mask or "
               "suit cuts it, a car cuts it 75%); a melee weapon loses 15% condition a hit on him; a slow shambler "
               "(0.40): range and kiting win; fire 6 hp a second",
        "win": _cells(melee=(0.3, 0.6, 0.8), gun=(0.5, 0.8, 0.9), mixed=(0.5, 0.8, 0.92)),
        "tactics": {"range": 1.6, "kite": 1.4, "fire": 1.4, "car": 1.1, "doors": 1.1, "scatter": 1.0, "melee": 0.55},
        "keep": {"gun": 9.0, "melee": 2.0}, "backoff": 55.0,
        "fire_immune": False, "charges": False, "danger_r": 6.0,
    },
    "patient": {
        "why": "400 hp, takes 85%; a gunshot up to 8; spits from 3 to 9 tiles every 9 s (12 damage, burning pools, an "
               "infection nothing cures); at half hp spits in pairs and calls 4-6 patients; a door or fence stops him "
               "(he never breaks one); slow (0.62)",
        "win": _cells(melee=(0.1, 0.35, 0.6), gun=(0.2, 0.5, 0.75), mixed=(0.2, 0.55, 0.78)),
        "tactics": {"range": 1.3, "kite": 1.3, "fire": 1.3, "car": 1.0, "doors": 1.6, "scatter": 1.2, "melee": 0.8},
        "keep": {"gun": 11.0, "melee": 2.0}, "backoff": 55.0,
        "fire_immune": False, "charges": False, "danger_r": 9.0,
    },
    "screamer": {
        "why": "150 hp, takes it all; a gunshot up to 8; screams every 10-15 s while anyone is within 35 tiles, each "
               "calling 100 zombies (maids, kin, sprinters among them): kill him fast or leave; never breaks a door; "
               "never runs",
        "win": _cells(melee=(0.3, 0.6, 0.75), gun=(0.45, 0.7, 0.8), mixed=(0.45, 0.75, 0.85)),
        "tactics": {"range": 1.3, "kite": 1.0, "fire": 1.2, "car": 1.1, "doors": 1.3, "scatter": 0.9, "melee": 0.9},
        "keep": {"gun": 10.0, "melee": 2.0}, "backoff": 60.0,
        "fire_immune": False, "charges": False, "danger_r": 2.0,
    },
    "witch": {
        "why": "150 hp (200 at an event); never strikes, but walks with a 200-strong horde and 6 guards; a guard near a "
               "shot's line blocks it, a hit from within 1.6 tiles never is; her dead rise again; fades away when hurt "
               "up close; a car ram does little and draws 12 of hers onto it; never breaks a door",
        "win": _cells(melee=(0.1, 0.35, 0.6), gun=(0.1, 0.3, 0.5), mixed=(0.1, 0.4, 0.65)),
        "tactics": {"range": 0.7, "kite": 0.8, "fire": 1.2, "car": 0.8, "doors": 1.2, "scatter": 1.0, "melee": 1.3},
        "keep": {"gun": 6.0, "melee": 1.5}, "backoff": 50.0,
        "fire_immune": False, "charges": False, "danger_r": 3.0,
    },
    "tank": {
        "why": "3000 hp; an ordinary hit (melee, a normal bullet, a wooden arrow) does exactly 1 a quarter of the time; "
               "only steel bolts and armour-piercing rounds hurt him; explosives do nothing; fire does nothing; his "
               "charge (4-15 tiles, after a 1.2 s roar) wrecks cars, smashes walls, doors and fences, does 40 and two "
               "fractures; then he stands winded 2.6 s (the window); a slam within 3 (radius 4.5, 15 and a fall)",
        "win": _cells(melee=(0.01, 0.03, 0.08), gun=(0.02, 0.06, 0.15), mixed=(0.02, 0.07, 0.16)),
        "tactics": {"range": 1.3, "kite": 1.3, "fire": 0.4, "car": 0.3, "doors": 0.2, "scatter": 2.0, "melee": 0.4},
        "keep": {"gun": 16.0, "melee": 3.0}, "backoff": 65.0,
        "fire_immune": True, "charges": True, "danger_r": 4.5,
    },
    "beast": {
        "why": "50-425 hp by kind and tier (+5% per 3 players over 3); a gunshot gets no x10 (1-3 a shot), melee up "
               "to 25; lunges, charges (4-12 tiles), gores and tramples; breaks player-built barriers",
        "win": _cells(melee=(0.4, 0.7, 0.85), gun=(0.2, 0.45, 0.65), mixed=(0.4, 0.72, 0.87)),
        "tactics": {"range": 0.6, "kite": 1.0, "fire": 1.0, "car": 1.0, "doors": 0.8, "scatter": 1.3, "melee": 1.4},
        "keep": {"gun": 8.0, "melee": 2.0}, "backoff": 45.0,
        "fire_immune": False, "charges": True, "danger_r": 2.5,
    },
}
# an unknown kind (a boss Zombita adds later): careful numbers until its own fights come in
PRIOR_DEFAULT = {
    "why": "an unknown boss: careful",
    "win": _cells(melee=(0.1, 0.35, 0.6), gun=(0.15, 0.4, 0.65), mixed=(0.15, 0.45, 0.7)),
    "tactics": {t: 1.0 for t in TACTICS},
    "keep": {"gun": 10.0, "melee": 2.0}, "backoff": 55.0,
    "fire_immune": False, "charges": False, "danger_r": 3.0,
}


def prior_of(kind):
    return PRIOR.get(kind, PRIOR_DEFAULT)


# ------------------------------------------------------------------------------------------------- blending
def blend(prior, data, n, k):
    """The prior's weight is k / (k + n); data None or n 0 = the prior."""
    if data is None or n <= 0:
        return prior
    return (prior * k + data * n) / (k + n)


def blend_mul(prior, data, n, k):
    """Tactic multipliers blend on the log scale (a 2x and a 0.5x meet at 1x)."""
    if data is None or n <= 0 or data <= 0 or prior <= 0:
        return prior
    return math.exp(blend(math.log(prior), math.log(data), n, k))


def prior_model():
    """The model as shipped with no data: the prior, every count 0."""
    kinds = {}
    for kind in list(PRIOR) + ["default"]:
        p = prior_of(kind) if kind != "default" else PRIOR_DEFAULT
        kinds[kind] = {
            "fights": 0, "resolved": 0, "trusted": False, "why": p["why"],
            "win": {b: dict(p["win"][b]) for b in BUCKETS},
            "cell_n": {b: {g: 0 for g in GEARS} for b in BUCKETS},
            "tactics": dict(p["tactics"]), "tactic_n": {t: 0 for t in TACTICS},
            "keep": dict(p["keep"]), "keep_n": 0, "backoff": p["backoff"], "backoff_n": 0,
            "fire_immune": p["fire_immune"], "charges": p["charges"], "danger_r": p["danger_r"],
        }
    return {"format": FORMAT, "version": VERSION, "source": "prior",
            "trust": {"kind": TRUST_KIND, "cell": TRUST_CELL, "k_cell": K_CELL, "k_tactic": K_TACTIC, "k_keep": K_KEEP},
            "sources": {"pulse_fights": 0, "log_fights": 0}, "kinds": kinds}


# ------------------------------------------------------------------------------------------------- the runtime
class BossTactics:
    """models/boss_tactics.json (or the prior when it is missing or broken), asked by crows.py."""

    def __init__(self, model=None):
        self.m = model if isinstance(model, dict) and model.get("format") == FORMAT else prior_model()
        self.kinds = self.m.get("kinds") or {}

    @classmethod
    def load(cls, folder=None):
        if folder is None:
            try:
                from .priors import MODELS_DIR as folder
            except Exception:  # noqa: BLE001 (a missing priors module: the prior)
                folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
        path = os.path.join(folder, FILE)
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("format") != FORMAT or d.get("version") != VERSION:
                raise ValueError("not a %s v%d file" % (FORMAT, VERSION))
            return cls(d)
        except FileNotFoundError:
            return cls(None)
        except Exception as e:  # noqa: BLE001 (a broken file must never stop the Brain)
            log.warning("boss tactics: %s unreadable (%s): the hand-written prior", path, e)
            return cls(None)

    def kind(self, kind):
        k = self.kinds.get(kind) or self.kinds.get("default")
        if k is None:
            k = prior_model()["kinds"]["default"]
        return k

    def odds(self, kind, n, gear):
        """Win odds for a group of n with this gear, the cell's fight count and whether it is trusted."""
        k = self.kind(kind)
        b = bucket(max(1, n))
        g = gear if gear in GEARS else "mixed"
        p = float(k["win"][b][g])
        cn = int(k.get("cell_n", {}).get(b, {}).get(g, 0))
        trusted = bool(k.get("trusted")) and cn >= TRUST_CELL
        return p, cn, trusted

    def plan(self, kind, n, guns, melee, has_fire=False, has_car=False):
        """Whether a squad may take this boss on and how. -> dict:
        engage (bool), odds, trusted, keep (tiles for a shooter), close (tiles for melee), use (ordered tactics that
        help: range, kite, fire, car, doors, scatter, melee), avoid (tactics that hurt), why (a short reason key)."""
        k = self.kind(kind)
        gear = gear_of(guns, melee)
        p, cn, trusted = self.odds(kind, n, gear)
        tac = k.get("tactics", {})
        use = sorted((t for t in TACTICS if tac.get(t, 1.0) > 1.05), key=lambda t: -tac.get(t, 1.0))
        avoid = [t for t in TACTICS if tac.get(t, 1.0) < 0.95]
        if not has_fire or k.get("fire_immune"):
            use = [t for t in use if t != "fire"]
        if not has_car:
            use = [t for t in use if t != "car"]
        # what the squad can do lifts its odds a little (a capped product of the tactics it will use)
        lift = 1.0
        for t in use[:3]:
            lift *= min(1.5, tac.get(t, 1.0)) ** 0.5
        eff = min(0.97, p * lift)
        need = ENGAGE_P if trusted else CAREFUL_P
        why = "odds" if eff >= need else ("odds_low" if trusted else "odds_low_untrusted")
        if n < 2:
            why = "never_alone"           # a squad never takes a boss on with one crow
        keep = k.get("keep", {})
        return {"engage": n >= 2 and eff >= need, "odds": round(eff, 3), "base": round(p, 3), "cell_n": cn,
                "trusted": trusted, "gear": gear, "keep": float(keep.get("gun", 10.0)),
                "close": float(keep.get("melee", 2.0)), "use": use, "avoid": avoid, "why": why,
                "charges": bool(k.get("charges")), "danger_r": float(k.get("danger_r", 3.0)),
                "backoff": float(k.get("backoff", 55.0))}

    def withdraw(self, kind, n0, alive, guns, melee, squad_hp, boss_hp, boss_hp0, elapsed):
        """Give the fight up? -> reason key or None. squad_hp: the members' mean hp (0..100); boss_hp / boss_hp0:
        its hp share now / when the squad engaged (0..1, -1 unknown); elapsed: s since it engaged."""
        k = self.kind(kind)
        if alive < 2:
            return "alone"
        if squad_hp >= 0 and squad_hp <= float(k.get("backoff", 55.0)):
            return "hurt"
        if n0 > 0 and (n0 - alive) / float(n0) >= LOST_SHARE - 1e-9 and (boss_hp < 0 or boss_hp > 0.5):
            return "losses"
        p, _, _ = self.odds(kind, alive, gear_of(guns, melee))
        if p < WITHDRAW_P and (boss_hp < 0 or boss_hp > 0.25):
            return "odds"
        if elapsed >= STALL_S and boss_hp >= 0 and boss_hp0 >= 0 and boss_hp0 - boss_hp < STALL_DROP:
            return "stalled"
        return None
