"""NPCs learn each player (lane KNOWYOU, 12-12; hand-over docs/LANE_KNOWYOU_2026-12-12.md).

Nin 12-12: "so good to a point players are like are you sure these are npcs they are learning on their own". The part
of that feeling that comes from being noticed and countered: NPCs remember your hours, your way in, your guns, how you
fight, where your base probably is and how you treat people, and act on it.

Fair: a book only grows from what an NPC saw or heard, what its camp or crew told it, or gossip
(server/ZNS/ZNS_KnowYou.lua decides what was observed; this module never sees a player it wasn't told about).

The rules are a line-for-line mirror of shared/ZNS/ZNS_KnowYouData.lua (parity: python/tests/test_knowyou.py, with
lupa the real Lua runs next to this). Lua keeps its own books and works alone (the public mod runs without the
engine); here the engine keeps the long copy in its memory file (table ky_books, capped and fading) and lends it to:
  * the Crow tactician (crows.py): traits_for(who) adds night and road habits and what any Crow saw outside a raid
    to the per-raid profile, so a squad picks its counter from everything the band knows
  * staff and research: `python -m zns_brain.knowyou dump <memory db>` (no names in research rows: ZNS_Outcome logs
    the adaptation events with study codes, the same privacy as Pulse)

Bridge lines (Lua -> engine), all `ky` with npc = "~ky": d = { c = circle, w = username, o = observation } (an
observation), { c, w, f = from circle, how = t | g } (a telling), { c, w, u = counter } (a counter used),
{ c, drop = 1 } (a Crow squad's buffer merged and gone). `lifeEnded` forgets the player everywhere (Nin 12-12: a dead
character is forgotten).
"""

import json
import logging
import math
import sqlite3
import sys

log = logging.getLogger("zns_brain.knowyou")

V = 1
HALF_D = 3
BASE_HALF_D = 9
FORGET_D = 30
FORGET_W = 0.2
CELL = 20
MAX_RT = 4
MAX_FV = 3
SNIPE_D = 15
MIN_N = 2.7
NIGHT_ON = 0.6
ROUTE_ON = 0.5
ROUTE_MIN = 2.7
SNIPE_MIN = 1.8
CAR_MIN = 1.8
RUSH_MIN = 2.7
VARIETY = 0.5
REPEAT = 2
MAX_COUNTERS = 3
VISIT_GAP_H = 6
MISSED_H = 72
REGULAR_N = 3
USUAL_SHARE = 0.35
LAST_KEEP_H = 72
LATE_NIGHT_MAX = 0.25
W = {"s": 1, "t": 0.7, "g": 0.4}
SRC_RANK = {"s": 3, "t": 2, "g": 1}
NIGHT_B = {1, 2, 8}
COUNTERS = ("nightWatch", "ambushRoad", "flankSniper", "blockRoad", "keepDistance")
COUNTER_RANK = {k: i + 1 for i, k in enumerate(COUNTERS)}
WARM_DEEDS = {"giftFood": "food", "giftDrink": "drink", "giftMedicine": "medicine", "giftWanted": "wanted",
              "treatWounds": "wounds", "savedLife": "saved", "helpedUp": "helpedUp", "savedFromZombie": "zombie",
              "traded": "trade", "tradeGenerous": "trade", "letIn": "letIn", "broughtBack": "broughtBack",
              "toldYourHome": "home"}
HELP_DEEDS = {"treatWounds", "savedLife", "helpedUp", "savedFromZombie", "broughtBack", "broughtFriendBack"}
KILL_DEEDS = {"sawKill"}
OBS_KINDS = ("see", "hear", "shot", "melee", "car", "base", "kill", "help", "trade", "deed")
OBS_KEYS = ("k", "src", "hod", "x", "y", "wt", "wk", "car", "inb", "d", "it", "dn", "m")

# the engine's copy: caps (Lua has its own, smaller)
MAX_BOOKS = 4000           # books in all; the ones with the oldest news go first
MAX_PER_CIRCLE = 64        # players one circle keeps
PRUNE_EVERY = 200          # lines between two prunes
MAX_CIRCLE = 64            # characters of a circle key
CROW_PREFIXES = ("c:", "s:")


# ------------------------------------------------------------------------------------------------ the pure rules
def r3(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = 0.0
    if not math.isfinite(v):
        v = 0.0
    return math.floor(v * 1000 + 0.5) / 1000


def bucket(hod):
    try:
        h = math.floor(float(hod))
    except (TypeError, ValueError):
        h = 0
    return math.floor((h % 24) / 3) + 1


def is_night(hod):
    return bucket(hod) in NIGHT_B


def new(now_h=0):
    return {"v": V, "h": now_h or 0, "at": now_h or 0, "n": 0, "hr": [0] * 8, "rt": [], "wp": {"g": 0, "m": 0},
            "st": {"r": 0, "s": 0, "c": 0, "b": 0}, "tr": {"k": 0, "h": 0}, "fv": [], "vn": 0}


def _f(v, d=0):
    try:
        v = float(v)
        return v if math.isfinite(v) else d
    except (TypeError, ValueError):
        return d


def fix(b, now_h=0):
    """A book read back from the store or from Lua: every part there, numbers numbers (KD.fix)."""
    if not isinstance(b, dict):
        return new(now_h)
    b["v"] = V
    b["h"] = _f(b.get("h"), now_h or 0)
    b["at"] = _f(b.get("at"), b["h"])
    b["n"] = _f(b.get("n"))
    hr = b.get("hr")
    if isinstance(hr, dict):        # Lua's empty or sparse table
        hr = [hr.get(i + 1, 0) for i in range(8)]
    hr = list(hr) if isinstance(hr, (list, tuple)) else []
    b["hr"] = [_f(hr[i]) if i < len(hr) else 0 for i in range(8)]
    for key, fields in (("wp", ("g", "m")), ("st", ("r", "s", "c", "b")), ("tr", ("k", "h"))):
        d = b.get(key) if isinstance(b.get(key), dict) else {}
        for f in fields:
            d[f] = _f(d.get(f))
        b[key] = d
    for key in ("rt", "fv"):
        v = b.get(key)
        b[key] = [e for e in v if isinstance(e, dict)] if isinstance(v, list) else []
    b["vn"] = int(_f(b.get("vn")))
    return b


def age(b, now_h):
    if b is None or now_h is None or now_h <= b["h"]:
        return b
    days = (now_h - b["h"]) / 24
    f = 0.5 ** (days / HALF_D)
    fb = 0.5 ** (days / BASE_HALF_D)
    b["n"] = r3(b["n"] * f)
    b["hr"] = [r3(v * f) for v in b["hr"]]
    for e in b["rt"]:
        e["w"] = r3(e["w"] * f)
    b["wp"]["g"], b["wp"]["m"] = r3(b["wp"]["g"] * f), r3(b["wp"]["m"] * f)
    st = b["st"]
    st["r"], st["s"], st["c"], st["b"] = r3(st["r"] * f), r3(st["s"] * f), r3(st["c"] * f), r3(st["b"] * f)
    b["tr"]["k"], b["tr"]["h"] = r3(b["tr"]["k"] * f), r3(b["tr"]["h"] * f)
    for e in b["fv"]:
        e["w"] = r3(e["w"] * f)
    if b.get("bs") is not None:
        b["bs"]["c"] = r3(b["bs"]["c"] * fb)
    b["h"] = now_h
    return b


def weight(b):
    st, tr, wp = b["st"], b["tr"], b["wp"]
    w = b["n"] + st["r"] + st["s"] + st["c"] + st["b"] + tr["k"] + tr["h"] + wp["g"] + wp["m"]
    if b.get("bs") is not None:
        w += b["bs"]["c"]
    for e in b["fv"]:
        w += e["w"]
    return r3(w)


def stale(b, now_h):
    if b is None:
        return True
    if now_h - b.get("at", b["h"]) > FORGET_D * 24:
        return True
    age(b, now_h)
    return weight(b) < FORGET_W


def list_add(lst, cap, match, make, w):
    for e in lst:
        if match(e):
            e["w"] = r3(e["w"] + w)
            return e
    e = make()
    e["w"] = r3(w)
    lst.append(e)
    if len(lst) > cap:
        lo = 0
        for i in range(1, len(lst)):
            if lst[i]["w"] < lst[lo]["w"]:
                lo = i
        lst.pop(lo)
    return e


def cell_add(b, x, y, w):
    cx, cy = math.floor(_f(x) / CELL), math.floor(_f(y) / CELL)
    return list_add(b["rt"], MAX_RT, lambda e: e["cx"] == cx and e["cy"] == cy, lambda: {"cx": cx, "cy": cy}, w)


def fv_add(b, t, w):
    if not isinstance(t, str) or not t:
        return None
    return list_add(b["fv"], MAX_FV, lambda e: e["t"] == t, lambda: {"t": t}, w)


def set_src(b, s):
    if s not in SRC_RANK:
        return
    if b.get("src") is None or SRC_RANK[s] > SRC_RANK[b["src"]]:
        b["src"] = s


def add(b, o, now_h):
    """One observation (KD.add)."""
    if b is None or not isinstance(o, dict):
        return b
    age(b, now_h)
    src = o.get("src") if o.get("src") in W else "s"
    w = W[src] * _f(o.get("m"), 1) if o.get("m") is not None else W[src]
    k = o.get("k")
    if k in ("see", "hear", "shot", "melee", "car"):
        tw = w * 0.5 if k == "hear" else w
        bk = bucket(o.get("hod"))
        b["hr"][bk - 1] = r3(b["hr"][bk - 1] + tw)
        b["n"] = r3(b["n"] + tw)
        if o.get("x") is not None and o.get("y") is not None:
            cell_add(b, o["x"], o["y"], tw)
    wp, st, tr = b["wp"], b["st"], b["tr"]
    if k == "see":
        if o.get("wk") == "gun":
            wp["g"] = r3(wp["g"] + w)
        elif o.get("wk") == "melee":
            wp["m"] = r3(wp["m"] + w)
        if isinstance(o.get("wt"), str) and o["wt"]:
            wp["t"], wp["tk"], wp["th"] = o["wt"], o.get("wk"), now_h
            if wp["tk"] is None:
                del wp["tk"]
        if o.get("car"):
            st["c"] = r3(st["c"] + w * 0.25)
        if o.get("inb"):
            st["b"] = r3(st["b"] + w)
    elif k == "shot":
        wp["g"] = r3(wp["g"] + w)
        if _f(o.get("d")) >= SNIPE_D:
            st["s"] = r3(st["s"] + w)
    elif k == "melee":
        wp["m"] = r3(wp["m"] + w)
        st["r"] = r3(st["r"] + w)
    elif k == "car":
        st["c"] = r3(st["c"] + w)
    elif k == "base":
        c = r3(min(1, w))
        if o.get("x") is not None and (b.get("bs") is None or c >= b["bs"]["c"]):
            b["bs"] = {"x": math.floor(_f(o["x"])), "y": math.floor(_f(o.get("y"))), "c": c, "s": src}
    elif k == "kill":
        tr["k"] = r3(tr["k"] + w)
    elif k == "help":
        tr["h"] = r3(tr["h"] + w)
    elif k == "trade":
        fv_add(b, o.get("it"), w)
    elif k == "deed":
        dn = o.get("dn") or ""
        word = WARM_DEEDS.get(dn)
        if word is not None:
            b["ls"] = {"k": word, "h": now_h}
        if dn in HELP_DEEDS:
            tr["h"] = r3(tr["h"] + w)
        if dn in KILL_DEEDS:
            tr["k"] = r3(tr["k"] + w)
    else:
        return b
    b["at"] = max(b.get("at") or 0, now_h)
    set_src(b, src)
    return b


def facts(b):
    hr = b["hr"]
    tot, ub = 0, 0
    for i in range(8):
        tot += hr[i]
        if hr[i] > hr[ub]:
            ub = i
    tot = r3(tot)
    st, tr = b["st"], b["tr"]
    f = {"tot": tot, "night": 0, "snipe": st["s"], "rush": st["r"], "car": st["c"], "inside": st["b"],
         "kills": tr["k"], "helps": tr["h"]}
    if tot > 0:
        f["night"] = r3((hr[0] + hr[1] + hr[7]) / tot)
        if hr[ub] >= 2 and hr[ub] / tot >= USUAL_SHARE:
            f["usual"] = ub + 1
    rtot, best = 0, None
    for e in b["rt"]:
        rtot += e["w"]
        if best is None or e["w"] > best["w"]:
            best = e
    if best is not None and rtot > 0 and best["w"] >= ROUTE_MIN and best["w"] / rtot >= ROUTE_ON:
        f["route"] = {"cx": best["cx"], "cy": best["cy"], "x": best["cx"] * CELL + CELL / 2,
                      "y": best["cy"] * CELL + CELL / 2, "w": best["w"], "share": r3(best["w"] / rtot)}
    wsum = b["wp"]["g"] + b["wp"]["m"]
    f["gun"] = r3(b["wp"]["g"] / wsum) if wsum > 0 else 0
    fav = None
    for e in b["fv"]:
        if fav is None or e["w"] > fav["w"]:
            fav = e
    if fav is not None:
        f["fav"] = {"t": fav["t"], "w": fav["w"]}
    return f


def counters(b, now_h):
    if b is None:
        return []
    age(b, now_h)
    f = facts(b)
    out = []
    rx = ry = None
    if f.get("route") is not None:
        rx, ry = f["route"]["x"], f["route"]["y"]

    def c(k, w, x=None, y=None):
        e = {"k": k, "w": w}
        if x is not None:
            e["x"], e["y"] = x, y
        out.append(e)

    if f["tot"] >= MIN_N and f["night"] >= NIGHT_ON:
        c("nightWatch", f["night"], rx, ry)
    if f.get("route") is not None:
        c("ambushRoad", f["route"]["share"], rx, ry)
    if f["snipe"] >= SNIPE_MIN:
        c("flankSniper", min(1, f["snipe"] / 4))
    if f["car"] >= CAR_MIN:
        c("blockRoad", min(1, f["car"] / 4), rx, ry)
    if f["rush"] >= RUSH_MIN and f["rush"] > f["snipe"]:
        c("keepDistance", min(1, f["rush"] / 6))
    for e in out:
        if b.get("uk") == e["k"] and (b.get("un") or 0) >= REPEAT:
            e["w"] = e["w"] * VARIETY
        e["w"] = r3(e["w"])
    # insertion sort, the same as Lua's: strongest first, ties in COUNTERS order
    for i in range(1, len(out)):
        e, j = out[i], i - 1
        while j >= 0 and (out[j]["w"] < e["w"] or (out[j]["w"] == e["w"] and
                                                   COUNTER_RANK[out[j]["k"]] > COUNTER_RANK[e["k"]])):
            out[j + 1] = out[j]
            j -= 1
        out[j + 1] = e
    return out[:MAX_COUNTERS]


def used(b, k):
    if b is None:
        return
    if b.get("uk") == k:
        b["un"] = (b.get("un") or 0) + 1
    else:
        b["uk"], b["un"] = k, 1


def traits(b, now_h):
    age(b, now_h)
    f = facts(b)
    wsum = b["wp"]["g"] + b["wp"]["m"]
    seen = min(1, wsum / 3)
    t = {"car": r3(min(1, f["car"] / 4)), "ranged": r3(f["gun"] * seen), "melee": r3((1 - f["gun"]) * seen),
         "building": r3(min(1, f["inside"] / 4)), "night": 0, "road": 0}
    if wsum <= 0:
        t["melee"] = 0
    if f["tot"] >= MIN_N:
        t["night"] = f["night"]
    if f.get("route") is not None:
        t["road"] = f["route"]["share"]
    return t


def greet_kind(b, now_h, hod, wt=None, wk=None):
    if b.get("lt") is None:
        return None
    gap = now_h - b["lt"]
    if b["vn"] >= REGULAR_N and gap >= MISSED_H:
        return "missed"
    if wk == "gun" and isinstance(wt, str) and b["wp"].get("t") is not None and b["wp"]["t"] != wt:
        return "newGun"
    f = facts(b)
    now = bucket(hod)
    usual = f.get("usual")
    if b["vn"] >= REGULAR_N and usual is not None:
        if now == usual:
            return "onTime"
        if now in NIGHT_B and usual not in NIGHT_B and f["night"] < LATE_NIGHT_MAX:
            return "late"
        if now in (2, 3) and usual >= 4 and usual not in NIGHT_B:
            return "early"
    if b.get("ls") is not None and b["ls"].get("g") is None and now_h - b["ls"]["h"] <= LAST_KEEP_H:
        return "last"
    return None


def visit(b, now_h, hod, wt=None, wk=None):
    if b is None:
        return None
    is_new = b.get("lt") is None or now_h - b["lt"] >= VISIT_GAP_H
    kind = None
    if is_new:
        kind = greet_kind(b, now_h, hod, wt, wk)
        b["vn"] += 1
        b["vs"] = now_h
        b["gk"], b["gh"] = kind, now_h
        if kind is None:
            del b["gk"]
        if kind == "last":
            b["ls"]["g"] = 1           # said once per good thing
    b["lt"] = now_h
    return kind


def tell(dst, src, how, now_h):
    if dst is None or src is None:
        return dst
    m = W.get(how, W["g"])
    if how != "t":
        how = "g"
    age(dst, now_h)
    age(src, now_h)
    dst["n"] = max(dst["n"], r3(src["n"] * m))
    dst["hr"] = [max(dst["hr"][i], r3(src["hr"][i] * m)) for i in range(8)]
    for e in src["rt"]:
        w2 = r3(e["w"] * m)
        hit = next((d for d in dst["rt"] if d["cx"] == e["cx"] and d["cy"] == e["cy"]), None)
        if hit is not None:
            hit["w"] = max(hit["w"], w2)
        else:
            cx, cy = e["cx"], e["cy"]
            list_add(dst["rt"], MAX_RT, lambda _e: False, lambda: {"cx": cx, "cy": cy}, w2)
    dw, sw = dst["wp"], src["wp"]
    dw["g"], dw["m"] = max(dw["g"], r3(sw["g"] * m)), max(dw["m"], r3(sw["m"] * m))
    if dw.get("t") is None and sw.get("t") is not None:
        dw["t"], dw["th"] = sw["t"], sw.get("th")
        if sw.get("tk") is not None:
            dw["tk"] = sw["tk"]
    for f in ("r", "s", "c", "b"):
        dst["st"][f] = max(dst["st"][f], r3(src["st"][f] * m))
    for f in ("k", "h"):
        dst["tr"][f] = max(dst["tr"][f], r3(src["tr"][f] * m))
    if src.get("bs") is not None:
        c = r3(src["bs"]["c"] * m)
        if dst.get("bs") is None or c > dst["bs"]["c"]:
            dst["bs"] = {"x": src["bs"]["x"], "y": src["bs"]["y"], "c": c, "s": how}
    dst["at"] = max(dst.get("at") or 0, src.get("at") or 0)
    set_src(dst, how)
    return dst


def clean_obs(o):
    """A bridge observation: known keys, short strings, finite numbers. None when it isn't one."""
    if not isinstance(o, dict) or o.get("k") not in OBS_KINDS:
        return None
    out = {}
    for k in OBS_KEYS:
        v = o.get(k)
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            if math.isfinite(v):
                out[k] = v
        elif isinstance(v, str) and len(v) <= 64:
            out[k] = v
    return out


# ------------------------------------------------------------------------------------------------ the engine's copy
class KnowYou:
    """The books in the engine's memory file (ky_books), fed by Lua's `ky` lines."""

    def __init__(self, db=None):
        self.db = db
        self.cache = {}
        self.lines = 0
        self.stats = {"obs": 0, "tells": 0, "used": 0, "drops": 0, "bad": 0, "forgot": 0, "pruned": 0}
        if db is not None:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS ky_books (circle TEXT NOT NULL, who TEXT NOT NULL, book TEXT NOT NULL,
                at REAL DEFAULT 0, PRIMARY KEY (circle, who));
            CREATE INDEX IF NOT EXISTS ky_books_who ON ky_books (who);
            CREATE INDEX IF NOT EXISTS ky_books_at ON ky_books (at);
            """)
            db.commit()

    # ---------------------------------------------------------------- storage
    def get(self, circle, who, now_h=0, make=False):
        key = (circle, who)
        b = self.cache.get(key)
        if b is None and self.db is not None:
            row = self.db.execute("SELECT book FROM ky_books WHERE circle=? AND who=?", key).fetchone()
            if row is not None:
                try:
                    b = fix(json.loads(row[0]), now_h)
                except (ValueError, TypeError):
                    b = None
        if b is None and make:
            b = new(now_h)
        if b is not None:
            self.cache[key] = b
        return b

    def put(self, circle, who, b):
        self.cache[(circle, who)] = b
        if self.db is not None:
            self.db.execute("INSERT OR REPLACE INTO ky_books (circle, who, book, at) VALUES (?, ?, ?, ?)",
                            (circle, who, json.dumps(b, separators=(",", ":")), b.get("at") or 0))

    def books_of(self, who):
        """Every (circle, book) about one player."""
        out = {}
        if self.db is not None:
            for circle, text in self.db.execute("SELECT circle, book FROM ky_books WHERE who=?", (who,)):
                try:
                    out[circle] = fix(json.loads(text))
                except (ValueError, TypeError):
                    pass
        for (circle, w), b in self.cache.items():
            if w == who:
                out[circle] = b
        return out

    def forget(self, who):
        """A player's character died: nobody knows the next one (Nin 12-12)."""
        n = 0
        for key in [k for k in self.cache if k[1] == who]:
            self.cache.pop(key, None)
            n += 1
        if self.db is not None:
            n = max(n, self.db.execute("DELETE FROM ky_books WHERE who=?", (who,)).rowcount or 0)
            self.db.commit()
        self.stats["forgot"] += n
        return n

    def drop_circle(self, circle):
        for key in [k for k in self.cache if k[0] == circle]:
            self.cache.pop(key, None)
        if self.db is not None:
            self.db.execute("DELETE FROM ky_books WHERE circle=?", (circle,))
        self.stats["drops"] += 1

    def prune(self, now_h):
        """Old and light books go; at most MAX_PER_CIRCLE players a circle and MAX_BOOKS in all."""
        if self.db is None:
            return 0
        gone = self.db.execute("DELETE FROM ky_books WHERE at < ?", (now_h - FORGET_D * 24,)).rowcount or 0
        for circle, n in self.db.execute("SELECT circle, count(*) FROM ky_books GROUP BY circle").fetchall():
            if n > MAX_PER_CIRCLE:
                gone += self.db.execute("DELETE FROM ky_books WHERE circle=? AND who IN (SELECT who FROM ky_books "
                                        "WHERE circle=? ORDER BY at LIMIT ?)",
                                        (circle, circle, n - MAX_PER_CIRCLE)).rowcount or 0
        n = self.db.execute("SELECT count(*) FROM ky_books").fetchone()[0]
        if n > MAX_BOOKS:
            gone += self.db.execute("DELETE FROM ky_books WHERE rowid IN (SELECT rowid FROM ky_books ORDER BY at "
                                    "LIMIT ?)", (n - MAX_BOOKS,)).rowcount or 0
        if gone:
            self.cache = {}
        self.stats["pruned"] += gone
        self.db.commit()
        return gone

    # ---------------------------------------------------------------- lines from Lua
    def on_line(self, msg, now_h):
        """A `ky` line. Returns what it did ("obs", "tell", "used", "drop") or None for a bad one."""
        d = msg.get("d") if isinstance(msg, dict) else None
        if not isinstance(d, dict):
            self.stats["bad"] += 1
            return None
        circle = d.get("c")
        if not isinstance(circle, str) or not circle or len(circle) > MAX_CIRCLE:
            self.stats["bad"] += 1
            return None
        did = None
        if d.get("drop"):
            self.drop_circle(circle)
            did = "drop"
        else:
            who = d.get("w")
            if not isinstance(who, str) or not who or len(who) > 64:
                self.stats["bad"] += 1
                return None
            if isinstance(d.get("o"), dict):
                o = clean_obs(d["o"])
                if o is None:
                    self.stats["bad"] += 1
                    return None
                b = age(self.get(circle, who, now_h, make=True), now_h)
                if o.get("k") == "see" and isinstance(d.get("vis"), (int, float)) and d["vis"]:
                    visit(b, now_h, o.get("hod"), o.get("wt"), o.get("wk"))   # from the book BEFORE this sighting
                add(b, o, now_h)
                self.put(circle, who, b)
                self.stats["obs"] += 1
                did = "obs"
            elif isinstance(d.get("f"), str):
                src = self.get(d["f"], who, now_h)
                if src is None:
                    return None
                b = tell(self.get(circle, who, now_h, make=True), src, d.get("how"), now_h)
                self.put(circle, who, b)
                self.stats["tells"] += 1
                did = "tell"
            elif d.get("u") in COUNTER_RANK:
                b = self.get(circle, who, now_h)
                if b is None:
                    return None
                used(b, d["u"])
                self.put(circle, who, b)
                self.stats["used"] += 1
                did = "used"
            else:
                self.stats["bad"] += 1
                return None
        self.lines += 1
        if self.lines % PRUNE_EVERY == 0:
            self.prune(now_h)
        elif self.db is not None:
            self.db.commit()
        return did

    # ---------------------------------------------------------------- for the Crow tactician
    def traits_for(self, who, now_h):
        """What the Crows (any camp, the band, a squad out now) know of `who`: crows.py TRAITS + night, road, each
        the highest any Crow circle has. {} when none."""
        if not who:
            return {}
        best = {}
        for circle, b in self.books_of(who).items():
            if not circle.startswith(CROW_PREFIXES):
                continue
            for k, v in traits(b, now_h).items():
                if v > best.get(k, 0):
                    best[k] = v
        return best

    def counters_for(self, circle, who, now_h):
        return counters(self.get(circle, who, now_h), now_h)


# ------------------------------------------------------------------------------------------------ staff and research
def dump(path, out=sys.stdout):
    """`python -m zns_brain.knowyou dump <memory db>`: every book as one line of facts (staff and research)."""
    db = sqlite3.connect(path)
    try:
        rows = db.execute("SELECT circle, who, book, at FROM ky_books ORDER BY who, circle").fetchall()
    except sqlite3.OperationalError:
        out.write("no ky_books table in %s\n" % path)
        return 0
    for circle, who, text, at in rows:
        try:
            b = fix(json.loads(text))
        except (ValueError, TypeError):
            continue
        f = facts(b)
        ctr = ",".join(c["k"] for c in counters(b, b["h"]))
        out.write("%s\t%s\tat=%.1f\tseen=%.2f\tnight=%.2f\tusual=%s\troute=%s\tgun=%.2f\tsnipe=%.2f\trush=%.2f"
                  "\tcar=%.2f\tcounters=%s\n" % (who, circle, at or 0, f["tot"], f["night"], f.get("usual"),
                                                 (f["route"]["share"] if f.get("route") else "-"), f["gun"],
                                                 f["snipe"], f["rush"], f["car"], ctr or "-"))
    return len(rows)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "dump":
        dump(sys.argv[2])
    else:
        print("usage: python -m zns_brain.knowyou dump <zns_memory_<world>.db>")
