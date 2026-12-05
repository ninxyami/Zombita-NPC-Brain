"""The money ledger for the Claude modes (docs/PYTHON_THINKS_PLAN_2026-11-03.md 7.2): every call's real token use and
cost, per real day and month, in its own SQLite file (zns_ai_spend.db: one for every save, so a new world never
resets the caps; the memory files are per world). A call is allowed only under the day cap, the month cap and
its model's calls-per-hour cap; past any of them the engine's own thinking answers (and one log line says so).

Prices (Anthropic first-party, per million tokens, from the claude-api reference, cached 2026-10-06). Batches cost
half. Cache reads at a tenth of the input price; cache writes at 1.25x. Unknown models count at the Sonnet price
(never under-count).
"""

import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("zns_brain.ai")

PRICES = {   # model -> (input, output) $ per million tokens
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
UNKNOWN = (2.00, 10.00)
BATCH = 0.5


def cost(model, usage, batch=False):
    """$ for one call's usage {input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens}."""
    pin, pout = PRICES.get(model, UNKNOWN)
    u = usage or {}
    usd = (u.get("input_tokens", 0) * pin + u.get("output_tokens", 0) * pout
           + u.get("cache_read_input_tokens", 0) * pin * 0.1
           + u.get("cache_creation_input_tokens", 0) * pin * 1.25) / 1e6
    return usd * (BATCH if batch else 1)


def usage_of(resp):
    """The usage numbers of an SDK message (or a dict), as a plain dict."""
    u = getattr(resp, "usage", None) if not isinstance(resp, dict) else resp.get("usage")
    if u is None:
        return {}
    get = (lambda k: u.get(k)) if isinstance(u, dict) else (lambda k: getattr(u, k, None))
    return {k: int(get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                           "cache_creation_input_tokens")}


SPEND_FILE = "zns_ai_spend.db"
COLS = "t, day, month, feature, model, batch, input_tokens, output_tokens, cache_read, usd"


class Ledger:
    """db: a file path (the engine: its own connection, usable from the live-mode worker threads, sweep 11-20 #17),
    or an open sqlite3 connection (tests; then only from the thread that made it). Every query holds the lock."""

    def __init__(self, db, settings, clock=time.time):
        self.own = isinstance(db, str)
        self.path = db if self.own else None
        if self.own:
            db = sqlite3.connect(db, check_same_thread=False)
        self.db = db
        self.lock = threading.RLock()
        self.s = settings
        self.clock = clock
        self.noticed = set()
        db.executescript("""
        CREATE TABLE IF NOT EXISTS ai_spend (id INTEGER PRIMARY KEY, t REAL NOT NULL, day TEXT NOT NULL,
            month TEXT NOT NULL, feature TEXT NOT NULL, model TEXT NOT NULL, batch INTEGER NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER, cache_read INTEGER, usd REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS ai_spend_day ON ai_spend (day);
        CREATE INDEX IF NOT EXISTS ai_spend_month ON ai_spend (month);
        """)
        db.commit()

    def _day(self, t=None):
        return time.strftime("%Y-%m-%d", time.gmtime(t if t is not None else self.clock()))

    def close(self):
        if self.own:
            with self.lock:
                self.db.close()

    def adopt(self, path):
        """Once, for a fresh spend file: the spend rows the old shared zns_memory.db kept (before the ledger had its
        own file), so this month's caps still count them. Returns how many rows came over."""
        if not path or not os.path.exists(path):
            return 0
        with self.lock:
            if self.db.execute("SELECT COUNT(*) FROM ai_spend").fetchone()[0] > 0:
                return 0
            src = sqlite3.connect(path)
            try:
                rows = src.execute("SELECT " + COLS + " FROM ai_spend").fetchall()
            except sqlite3.Error:
                rows = []
            finally:
                src.close()
            if rows:
                self.db.executemany("INSERT INTO ai_spend (" + COLS + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
                self.db.commit()
                log.info("money ledger: %d earlier spend rows taken over from %s", len(rows), path)
            return len(rows)

    def spent(self, period="day"):
        t = self.clock()
        with self.lock:
            if period == "day":
                row = self.db.execute("SELECT COALESCE(SUM(usd), 0) FROM ai_spend WHERE day=?",
                                      (self._day(t),)).fetchone()
            else:
                row = self.db.execute("SELECT COALESCE(SUM(usd), 0) FROM ai_spend WHERE month=?",
                                      (self._day(t)[:7],)).fetchone()
        return row[0]

    def calls_last_hour(self, model):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM ai_spend WHERE model=? AND t>=? AND batch=0",
                                   (model, self.clock() - 3600)).fetchone()[0]

    def allow(self, feature, model, estimate_usd=0.0, batch=False):
        """May this call go out? (True, None) or (False, why). Live calls also count against the per-hour caps."""
        with self.lock:
            return self._allow(feature, model, estimate_usd, batch)

    def _allow(self, feature, model, estimate_usd, batch):
        if self.spent("day") + estimate_usd > self.s["cap_day_usd"]:
            return self._no("day cap $%.2f reached" % self.s["cap_day_usd"])
        if self.spent("month") + estimate_usd > self.s["cap_month_usd"]:
            return self._no("month cap $%.2f reached" % self.s["cap_month_usd"])
        if not batch:
            per_h = self.s["haiku_per_hour"] if "haiku" in model else self.s["sonnet_per_hour"]
            if self.calls_last_hour(model) >= per_h:
                return self._no("%s: %d calls this hour" % (model, per_h))
        return True, None

    def _no(self, why):
        key = (self._day(), why)
        if key not in self.noticed:
            self.noticed.add(key)
            log.warning("AI call refused: %s (the engine's own thinking answers instead)", why)
        return False, why

    def record(self, feature, model, usage, batch=False):
        t = self.clock()
        usd = cost(model, usage, batch)
        with self.lock:
            self.db.execute("INSERT INTO ai_spend (" + COLS + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (t, self._day(t), self._day(t)[:7], feature, model, 1 if batch else 0,
                             usage.get("input_tokens", 0), usage.get("output_tokens", 0),
                             usage.get("cache_read_input_tokens", 0), usd))
            self.db.commit()
        return usd

    def report(self):
        return {"day_usd": round(self.spent("day"), 4), "month_usd": round(self.spent("month"), 4),
                "cap_day_usd": self.s["cap_day_usd"], "cap_month_usd": self.s["cap_month_usd"]}
