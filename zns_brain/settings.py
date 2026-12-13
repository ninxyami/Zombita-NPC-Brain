"""The engine's settings: one plain text file, `zns_brain.cfg`, next to the bridge files (the game's Zomboid/Lua folder)
or wherever --config points. One `name = value` per line, # for notes. Every line is optional; a missing file means
the defaults: the living diary ON (Nin 11-03: "keep living diary as default"), live mode OFF.

The diary runs only with a key (ANTHROPIC_API_KEY in the environment, never in this file): no key = it simply doesn't
run, one line in the log and the admin panel, and the anthropic library is never imported.

    diary = on        # the living diary (default), on the REAL clock (Nin 11-11): once a real hour every NPC with
                      # something new thinks it over (Haiku, batched, half price): its short-term memory; once a
                      # real day Sonnet (batched) turns that into long-term memory: lasting moments, lessons,
                      # people, its story and goal. `diary = off` to stop it
    diary_haiku_every = 1h      # how often (30m, 1h, 2h...); the server's day length doesn't matter
    diary_sonnet_every = 24h    # the long-term review (12h, 24h, 2d...)
    live = on         # live (default off): Haiku for close calls and typed talk in their own words, Sonnet for big
                      # life choices

Money caps (for both modes together): cap_day_usd, cap_month_usd, haiku_per_hour, sonnet_per_hour.
"""

import logging
import os

log = logging.getLogger("zns_brain.settings")

FILE = "zns_brain.cfg"

DEFAULTS = {
    "diary": True,             # the living diary: on by default, runs only with a key
    "live": False,
    "diary_model": "claude-haiku-5-5",
    "review_model": "claude-sonnet-5-5",
    "live_model": "claude-haiku-5-5",
    "big_model": "claude-sonnet-5-5",
    "cap_day_usd": 1.0,
    "cap_month_usd": 20.0,
    "haiku_per_hour": 300,
    "sonnet_per_hour": 30,
    "diary_haiku_every": "1h",     # real time between two short-term reflections (Haiku), see duration()
    "diary_sonnet_every": "24h",   # real time between two long-term reviews (Sonnet)
    "pulse_priors": True,          # the Pulse models (python/zns_brain/models) weigh the engine's choices
    "npc_learning": True,          # the learning loop (learning.py): NPCs' fights tilt their next ones (live flag
                                   # npcLearning in game stops it too)
}
DURATIONS = ("diary_haiku_every", "diary_sonnet_every")
MIN_EVERY_S = 600                  # never more often than every 10 real minutes (the money caps still apply)
# names that used to mean something: a clear word instead of "unknown setting"
RETIRED = {"diary_hour": "the diary runs on the real clock now: use diary_haiku_every / diary_sonnet_every",
           "review_days": "the diary runs on the real clock now: use diary_sonnet_every (e.g. 24h)"}
SECRET_WORDS = ("key", "token", "secret", "password")


def parse(text):
    """`name = value` lines -> dict of the known names with typed values; unknown names and bad values are logged and
    skipped (a typo never stops the engine)."""
    out = {}
    for n, raw in enumerate((text or "").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            log.warning("%s line %d: no '=' (%s)", FILE, n, line)
            continue
        name, value = (s.strip() for s in line.split("=", 1))
        name = name.lower()
        if any(w in name for w in SECRET_WORDS):
            log.warning("%s line %d: keys don't belong in this file; set ANTHROPIC_API_KEY in the environment", FILE, n)
            continue
        if name in RETIRED:
            log.warning("%s line %d: '%s' is no longer used (%s)", FILE, n, name, RETIRED[name])
            continue
        if name not in DEFAULTS:
            log.warning("%s line %d: unknown setting '%s'", FILE, n, name)
            continue
        want = DEFAULTS[name]
        try:
            if name in DURATIONS:
                duration(value)
                out[name] = value.strip().lower()
            elif isinstance(want, bool):
                v = value.lower()
                if v not in ("on", "off", "yes", "no", "true", "false", "1", "0"):
                    raise ValueError(value)
                out[name] = v in ("on", "yes", "true", "1")
            elif isinstance(want, int):
                out[name] = int(value)
            elif isinstance(want, float):
                out[name] = float(value)
            else:
                out[name] = value
        except ValueError:
            log.warning("%s line %d: bad value for %s: %s", FILE, n, name, value)
    return out


def load(folder=None, path=None, overrides=None):
    """The settings: defaults, then the file (if there is one), then overrides (command-line flags)."""
    s = dict(DEFAULTS)
    p = path or (os.path.join(folder, FILE) if folder else None)
    if p and os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            s.update(parse(f.read()))
    for k, v in (overrides or {}).items():
        if v is not None and k in DEFAULTS:
            s[k] = v
    return s


def duration(v):
    """'30m', '1h', '24h', '2d' or plain seconds -> seconds (at least MIN_EVERY_S). ValueError when it isn't one."""
    t = str(v).strip().lower()
    mul = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(t[-1:], None)
    n = float(t[:-1] if mul else t)
    if n <= 0:
        raise ValueError(v)
    return max(MIN_EVERY_S, n * (mul or 1))


def any_ai(s):
    return bool(s.get("diary") or s.get("live"))
