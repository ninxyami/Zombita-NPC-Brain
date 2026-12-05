"""Moodlets and emotions: the read side of ZNS_Mood.lua, for the Python brain.

Lua owns the moodlets (it adds, renews and ends them, and stores rec.emo / rec.emoLv). Python reads the snapshot's
rec.moodlets to work out the same dominant emotion when it projects a record forward, and to know why an NPC feels
the way it does. The words (labels, reasons) stay in ZNS_MoodData.lua; the snapshot carries them ready-made as
rec.feel ("Very sad: lost Tom") and rec.why (the top three reasons).
"""

from .schema import _or

# ZNS_MoodData.EMOTIONS order (the tie-break: first wins) and MD.LEVELS
EMOTIONS = ["grieving", "scared", "angry", "sad", "tense", "uncomfortable", "happy", "flirty", "confident",
            "playful", "inspired", "bored"]
LEVELS = [8, 20, 40]


def _moodlets(rec):
    lst = rec.get("moodlets")
    return lst if isinstance(lst, list) else []


def points(rec):
    """Emotion -> points: every moodlet feeding it, good or bad, counts (the Sims 4 rule)."""
    out = {}
    for m in _moodlets(rec):
        if not isinstance(m, dict) or m.get("e") is None:
            continue
        p = m.get("p")
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            out[m["e"]] = out.get(m["e"], 0) + abs(p * _or(m.get("n"), 1))
    return out


def dominant(rec):
    """Mo.dominant: (emotion, strength 1..3, points), or (None, 0, points) when nothing is strong enough."""
    pts = points(rec)
    best, bp = None, 0
    for e in EMOTIONS:
        v = pts.get(e, 0)
        if v > bp:
            best, bp = e, v
    if best is None or bp < LEVELS[0]:
        return None, 0, bp
    lv = 3 if bp >= LEVELS[2] else (2 if bp >= LEVELS[1] else 1)
    return best, lv, bp


def expire(rec, h):
    """Drop moodlets whose time is up (Mo.tick's first step) and refresh rec.emo / rec.emoLv."""
    lst = rec.get("moodlets")
    if isinstance(lst, list):
        rec["moodlets"] = [m for m in lst if isinstance(m, dict) and isinstance(m.get("u"), (int, float))
                           and m["u"] > h]
        if not rec["moodlets"]:
            rec["moodlets"] = None
    e, lv, _ = dominant(rec)
    rec["emo"] = e
    rec["emoLv"] = lv if e is not None else None
