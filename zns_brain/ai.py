"""The two Claude modes (docs/PYTHON_THINKS_PLAN_2026-11-03.md section 7), both OFF by default (settings.py).

With both off nothing here is ever built: the anthropic library isn't imported and no request goes out. Turned on
(one line in zns_brain.cfg plus ANTHROPIC_API_KEY in the environment), every call goes through the money ledger
(ai_budget.py) and every answer is optional: slow, refused, over budget or broken = the engine's own thinking.

- Living diary (`diary = on`), on the real clock (Nin 11-11): once a real hour every NPC with something new thinks
  it over (claude-haiku-5-5): its short-term memory (a diary line, who it trusts more or less and why, worries, what
  it does next). Once a real day claude-sonnet-5-5 consolidates that into its LONG-TERM memory, like sleep: lasting
  moments, lessons and beliefs about places, people and itself, how it sees each person, its story and goal; the
  hourly thoughts fade. Not urgent, so both go through the Message Batches API at half price. Without a key the
  engine's own memory (memory.py forgetting, mind.py opinions) is all there is, as before.
- Live (`live = on`): claude-haiku-5-5 for close calls (the engine's top two options within 10%) and for typed talk in
  its own words (llm.py), claude-sonnet-5-5 for big life choices (move out, leave, pair up, join a group or a player).
"""

import json
import logging
import time

from . import ai_budget
from . import cast
from . import memory as M
from . import settings as S

log = logging.getLogger("zns_brain.ai")

PERSONA = (
    "You are the inner voice of one survivor in a zombie apocalypse (Project Zomboid, Knox County, Kentucky, some "
    "weeks after the dead started walking). Think like that person: practical, scared of the dead, careful with "
    "strangers, loyal to friends. Use plain everyday words, short sentences, no dashes, no lists in prose. You only "
    "know what this person saw, heard or was told. Answer only with the JSON asked for.")

JUDGE_SCHEMA = {"type": "object", "properties": {"pick": {"type": "integer"}, "reason": {"type": "string"}},
                "required": ["pick", "reason"], "additionalProperties": False}
BIG_SCHEMA = {"type": "object", "properties": {"go": {"type": "boolean"}, "reason": {"type": "string"}},
              "required": ["go", "reason"], "additionalProperties": False}
HOUR_SCHEMA = {
    "type": "object",
    "properties": {
        "diary": {"type": "string"},
        "trust": {"type": "array", "items": {"type": "object", "properties": {
            "who": {"type": "string"}, "change": {"type": "string", "enum": ["up", "down", "same"]},
            "why": {"type": "string"}}, "required": ["who", "change", "why"], "additionalProperties": False}},
        "worries": {"type": "array", "items": {"type": "string"}},
        "next": {"type": "array", "items": {"type": "object", "properties": {
            "do": {"type": "string", "enum": ["food_run", "rest", "visit", "stock_up", "fix_home", "help_friend",
                                              "stay_home", "explore"]},
            "who": {"type": "string"}, "why": {"type": "string"}}, "required": ["do", "who", "why"],
            "additionalProperties": False}},
    },
    "required": ["diary", "trust", "worries", "next"], "additionalProperties": False}
# the daily review = its long-term memory (Nin 11-11: like sleep consolidating a day)
LONG_SCHEMA = {
    "type": "object",
    "properties": {
        "memories": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "why": {"type": "string"}}, "required": ["text", "why"],
            "additionalProperties": False}},
        "lessons": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"},
            "about": {"type": "string", "enum": ["place", "person", "self", "world"]},
            "ref": {"type": "string"},
            "sign": {"type": "string", "enum": ["good", "bad"]},
            "when": {"type": "string", "enum": ["day", "night", "any"]}},
            "required": ["text", "about", "ref", "sign", "when"], "additionalProperties": False}},
        "people": {"type": "array", "items": {"type": "object", "properties": {
            "who": {"type": "string"},
            "feel": {"type": "string", "enum": ["trust", "wary", "fond", "angry", "grateful", "neutral"]},
            "why": {"type": "string"}}, "required": ["who", "feel", "why"], "additionalProperties": False}},
        "story": {"type": "string"},
        "goal": {"type": "string"},
        "big_choice": {"type": "string", "enum": ["stay", "move_out", "leave_area", "pair_up", "join_group", "none"]},
        "why": {"type": "string"},
    },
    "required": ["memories", "lessons", "people", "story", "goal", "big_choice", "why"], "additionalProperties": False}
FEEL_W = {"trust": 6, "fond": 4, "grateful": 6, "wary": -4, "angry": -6, "neutral": 0}
SAY_MAX = 64            # an own-words reason rides in why.v (Lua keeps short values)


def text_of(msg):
    content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
    out = []
    for b in content or []:
        t = getattr(b, "type", None) if not isinstance(b, dict) else b.get("type")
        if t == "text":
            out.append(getattr(b, "text", None) if not isinstance(b, dict) else b.get("text"))
    return "".join(x for x in out if x)


def parse_json(text):
    try:
        v = json.loads(text or "")
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def short(s, n=SAY_MAX):
    s = " ".join(str(s or "").replace("—", ",").replace("–", ",").split())
    return s if len(s) <= n else s[:n - 1].rsplit(" ", 1)[0] + "."


class Claude:
    """The one Anthropic client, built on first use only. `sdk` is injectable (tests: a fake, no network)."""

    def __init__(self, settings, ledger, env, sdk=None):
        self.s = settings
        self.ledger = ledger
        self.env = env
        self._sdk = sdk
        self._client = None
        self.fallbacks = True        # the server-side refusal fallback (Sonnet only; dropped if the account refuses it)

    def available(self):
        if not (self.s.get("diary") or self.s.get("live")):
            return False
        if not (self.env.get("ANTHROPIC_API_KEY") or self.env.get("ANTHROPIC_AUTH_TOKEN")):
            return False
        if self._sdk is None:
            try:
                import anthropic          # only ever imported here, and only with a mode on and a key set
            except ImportError:
                log.warning("a Claude mode is on but the anthropic package isn't installed (pip install anthropic)")
                self._sdk = False
                return False
            self._sdk = anthropic
        return self._sdk is not False

    def client(self):
        if self._client is None:
            self._client = self._sdk.Anthropic()
        return self._client

    def ask(self, feature, model, user, schema, effort="low", timeout=20.0, max_tokens=2048):
        """One live call: JSON per schema, or None (off, over a cap, slow, refused, broken). Recorded in the ledger."""
        if not self.available():
            return None
        ok, why = self.ledger.allow(feature, model, ai_budget.cost(model, {"input_tokens": 3000,
                                                                           "output_tokens": 600}))
        if not ok:
            return None
        a = self._sdk
        kw = dict(model=model, max_tokens=max_tokens, cache_control={"type": "ephemeral"}, system=PERSONA,
                  messages=[{"role": "user", "content": user}],
                  output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}})
        c = self.client().with_options(timeout=timeout, max_retries=0)
        try:
            if self.fallbacks and "haiku" not in model:
                resp = c.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
            else:
                resp = c.messages.create(**kw)
        except a.BadRequestError as e:
            if self.fallbacks and "haiku" not in model:
                log.warning("bad request with refusal fallbacks on (%s); going on without them", e.message)
                self.fallbacks = False
                return self.ask(feature, model, user, schema, effort, timeout, max_tokens)
            log.warning("%s: bad request: %s", feature, e.message)
            return None
        except a.APIStatusError as e:
            log.warning("%s: API error %s", feature, e.status_code)
            return None
        except a.APIConnectionError:
            log.warning("%s: network error or timeout", feature)
            return None
        self.ledger.record(feature, model, ai_budget.usage_of(resp))
        if getattr(resp, "stop_reason", None) == "refusal":
            log.info("%s: refused, the engine's own choice stands", feature)
            return None
        return parse_json(text_of(resp))


class Jobs:
    """Live calls run off the main loop: submit a function, poll for finished ones. `executor` is injectable."""

    def __init__(self, executor=None):
        if executor is None:
            from concurrent.futures import ThreadPoolExecutor
            executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="zns-ai")
        self.pool = executor
        self.jobs = {}

    def submit(self, key, fn, *a):
        if key in self.jobs:
            return False
        self.jobs[key] = self.pool.submit(fn, *a)
        return True

    def done(self, key):
        f = self.jobs.get(key)
        return f is not None and f.done()

    def take(self, key):
        f = self.jobs.pop(key, None)
        if f is None:
            return None
        try:
            return f.result()
        except Exception as e:           # a provider bug must never stop the loop
            log.warning("AI job %s failed: %s", key, e)
            return None

    def drop(self, key):
        """Forget a job nobody waits for any more (a close call past its deadline): cancelled if it hasn't started,
        so it isn't paid for. Before 11-27 every late close call stayed in `jobs` for good."""
        f = self.jobs.pop(key, None)
        if f is not None:
            f.cancel()

    def close(self):
        shutdown = getattr(self.pool, "shutdown", None)
        if shutdown:
            shutdown(wait=False)


# ---------------------------------------------------------------- live: close calls and big choices
def describe_options(opts, n=3):
    out = []
    for i, o in enumerate(opts[:n]):
        bits = [o.name]
        if o.p.get("who"):
            bits.append("with " + str(o.p["who"]))
        if o.why:
            bits.append("(" + o.why[0].replace("_", " ") + ")")
        if o.src.startswith("offer:"):
            bits.append("(an idea from " + o.src[6:] + ")")
        out.append("%d. %s, score %.2f" % (i, " ".join(bits), o.score))
    return out


def who_line(rec):
    """A cast member's written life and its bitterness in one sentence (cast.py), with a leading space; "" = none."""
    s = cast.short_line(rec or {})
    return (" " + s) if s else ""


def judge_prompt(name, rec, ctx, opts):
    needs = rec.get("needs") or {}
    return ("You are %s.%s Right now it is %s:00, danger %.1f. Needs (100 = fine): hunger %s, thirst %s, energy %s, "
            "social %s. Your options, best first by your gut:\n%s\nPick the one this person would really do. Give a "
            "reason in their voice, one short sentence." %
            (name, who_line(rec), ctx.get("hour", "?"), ctx.get("danger") or 0, needs.get("hunger"), needs.get("thirst"),
             needs.get("energy"), needs.get("social"), "\n".join(describe_options(opts))))


def big_prompt(name, rec, choice, detail, memories):
    return ("You are %s.%s You are thinking about a big change: %s (%s). What you remember lately:\n%s\nWould you really "
            "do it now? Answer go true or false, and a reason in your voice, one short sentence." %
            (name, who_line(rec), choice.replace("_", " "), detail, "\n".join("- " + m for m in memories) or "- nothing much"))


# ---------------------------------------------------------------- the living diary (batched, on the real clock)
def mind_lines(long_term):
    """What it already holds for good (the long-term memory), for both prompts."""
    out = []
    story = [m["text"] for m in long_term if m["kind"] == "story"]
    if story:
        out.append("Who you are, as you see it: " + story[0])
    goal = [m["text"] for m in long_term if m["kind"] == "goal"]
    if goal:
        out.append("What you want: " + goal[0])
    lessons = [m for m in long_term if m["kind"] == "lesson"]
    if lessons:
        out.append("What you have learned:")
        out += ["- %s [%s %s %s %s]" % (m["text"], m["about"], m["ref"] or "-", m["sign"], m["when"] or "any")
                for m in lessons]
    kept = [m["text"] for m in long_term if m["kind"] == "memory"][:8]
    if kept:
        out.append("Moments you will not forget:")
        out += ["- " + t for t in kept]
    return out


def people_lines(people):
    if not people:
        return []
    return ["People you know (trust -1..1, how sure 0..1):"] + [
        "- %s: trust %.2f, sure %.2f%s" % (p["who"], p["trust"], p["sure"],
                                           (", because " + p["why"]) if p.get("why") else "") for p in people]


def life_lines(rec):
    """A cast member's written life (cast.py) and its bitterness, for the diary prompts. [] = none."""
    lines = cast.persona_lines(rec or {}) + cast.bitter_lines(rec or {})
    return (["Who you were before all this, and are:"] + lines) if lines else []


def hour_prompt(name, rec, events, people, promises, goals, long_term):
    lines = ["You are %s. A little while has passed; think it over." % name]
    lines += life_lines(rec)
    needs = rec.get("needs") or {}
    lines.append("How you are (100 = fine): " + ", ".join("%s %s" % (k, needs[k]) for k in sorted(needs)))
    lines += mind_lines(long_term)
    lines.append("What happened since you last thought it over:")
    lines += ["- " + e for e in events]
    lines += people_lines(people)
    if promises:
        lines.append("Promises:")
        lines += ["- " + p for p in promises]
    if goals:
        lines.append("What you had in mind: " + ", ".join(goals))
    lines.append("Write one diary line (under 30 words). Say who you trust more or less and why, what worries you, "
                 "and up to 3 things you will do next (who = a name or empty).")
    return "\n".join(lines)


def review_prompt(name, rec, events, notes, people, promises, places, long_term):
    lines = ["You are %s, falling asleep after a long stretch. Like sleep does, sort it out: what stays with you for "
             "good, what you learned, and what can fade." % name]
    lines += life_lines(rec)
    lines += mind_lines(long_term)
    lines.append("What happened (the big things first):")
    lines += ["- " + e for e in events] or ["- nothing much"]
    if notes:
        lines.append("What you thought along the way:")
        lines += ["- " + n for n in notes]
    lines += people_lines(people)
    if promises:
        lines.append("Promises:")
        lines += ["- " + p for p in promises]
    if places:
        lines.append("Places you know (use the key in a lesson about a place):")
        lines += ["- %s: %s%s" % (p["key"], p["kinds"] or "a building", p["note"]) for p in places]
    lines.append(
        "Answer with: memories = up to 5 NEW moments from this stretch that will stay with you for good (empty if "
        "none mattered); lessons = your whole list of lessons and beliefs now, up to 8, keeping old ones that still "
        "hold, changing or dropping the rest (about: place with its key as ref, person with their name as ref, self "
        "or world with an empty ref; sign good or bad; when day, night or any); people = how you feel about each "
        "person and why; story = who you are now, two or three sentences; goal = what you want now; big_choice and "
        "why.")
    return "\n".join(lines)


class Diary:
    """The living diary on the REAL clock (Nin 11-11), so a server's day length never changes its cost:
    - short-term: every `diary_haiku_every` (1 h) every NPC with something new thinks it over (Haiku): a diary
      line, who it trusts more or less, worries, what it will do next;
    - long-term: every `diary_sonnet_every` (24 h) Sonnet consolidates it like sleep: the moments that mattered
      become lasting memories, repeated experience becomes lessons and beliefs (places, people, itself), how it
      sees each person (with reasons), its story and goal; the hourly thoughts it consolidated fade.
    Both go through the Message Batches API (half price), the ledger and the caps. The times live in the memory
    file, so a restart neither repeats nor skips a run (one run after a long stop, never a pile of them)."""

    POLL_S = 60
    KINDS = (("hour", "diary_haiku_every"), ("day", "diary_sonnet_every"))
    EST = {"hour": {"input_tokens": 1500, "output_tokens": 500}, "day": {"input_tokens": 2500, "output_tokens": 700}}

    def __init__(self, mem, mind, claude, settings, send_fact=None, clock=time.monotonic, now=time.time):
        self.mem, self.mind, self.claude, self.s = mem, mind, claude, settings
        self.send_fact = send_fact
        self.clock, self.now = clock, now
        self.polled = None
        mem.db.executescript("""
        CREATE TABLE IF NOT EXISTS diary_batches (id TEXT PRIMARY KEY, day INTEGER, created REAL, state TEXT);
        CREATE TABLE IF NOT EXISTS diary_days (npc TEXT NOT NULL, day INTEGER NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY (npc, day, kind));
        """)
        cols = [r[1] for r in mem.db.execute("PRAGMA table_info(diary_batches)")]
        if "kind" not in cols:
            mem.db.execute("ALTER TABLE diary_batches ADD COLUMN kind TEXT")
        if "gt" not in cols:
            mem.db.execute("ALTER TABLE diary_batches ADD COLUMN gt REAL")
        mem.db.commit()

    def every(self, key):
        try:
            return S.duration(self.s.get(key) or S.DEFAULTS[key])
        except ValueError:
            return S.duration(S.DEFAULTS[key])

    def last(self, kind):
        """(real time, game time) of the latest run of this kind, or None."""
        row = self.mem.db.execute("SELECT created, gt FROM diary_batches WHERE kind=? ORDER BY created DESC LIMIT 1",
                                  (kind,)).fetchone()
        return (row[0], row[1]) if row else None

    def mark(self, bid, kind, gt, state):
        self.mem.db.execute("INSERT OR REPLACE INTO diary_batches (id, day, created, state, kind, gt) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (bid, int((gt or 0) // 86400), self.now(), state, kind, gt))
        self.mem.db.commit()

    def due(self, kind, every_key, gt):
        """True when a run of this kind is due. The very first time only starts its clock (no burst on install)."""
        last = self.last(kind)
        if last is None:
            self.mark("start-%s-%d" % (kind, int(self.now())), kind, gt, "start")
            return False
        return self.now() - last[0] >= self.every(every_key)

    def tick(self, gt):
        """Call every loop: starts a run when its real time has come, applies finished ones (checked every POLL_S)."""
        if not self.s.get("diary") or not self.claude.available():
            return
        for kind, every_key in self.KINDS:
            if self.due(kind, every_key, gt):
                self.submit(kind, gt)
        now = self.clock()
        if self.polled is None or now - self.polled >= self.POLL_S:
            self.polled = now
            self.collect(gt)

    def since(self, kind, gt, fallback_h):
        """The game time its last run of this kind looked up to (what's new is after it)."""
        row = self.mem.db.execute("SELECT gt FROM diary_batches WHERE kind=? AND gt IS NOT NULL "
                                  "ORDER BY created DESC LIMIT 1", (kind,)).fetchone()
        g = row[0] if row else None
        return g if g is not None and g <= gt else gt - fallback_h * 3600

    def events_since(self, npc, since, limit):
        evs = [e for e in self.mem.events(npc, since_gt=since, limit=60) if e["gt"] > since]
        evs = sorted(evs, key=lambda e: -(e.get("imp") or 0))[:limit]
        return [M.event_line(e) if e["kind"] in M.STORY_KINDS else      # the fallen, the cast: in words
                "%s%s%s" % (e["kind"], (" (" + e["who"] + ")") if e.get("who") else "",
                            (": " + e["text"][:80]) if e.get("text") else "") for e in evs]

    def people_of(self, npc, rec, gt):
        out = []
        for p in self.mem.people(npc)[:8]:
            t, sure, why = self.mind.opinion(npc, p["who"], gt, rec)
            out.append({"who": p["who"], "trust": t, "sure": sure, "why": why})
        return out

    def promises_of(self, npc):
        return ["%s %s (%s)" % ("I promised" if p["mine"] else p["who"] + " promised me", p["what"], p["who"])
                for p in self.mind.promises(npc)]

    def request(self, npc, kind, user):
        day = kind == "day"
        return {"custom_id": "%s|%s" % (npc, kind),
                "params": {"model": self.s["review_model"] if day else self.s["diary_model"],
                           "max_tokens": 4096 if day else 2048,
                           "system": [{"type": "text", "text": PERSONA, "cache_control": {"type": "ephemeral"}}],
                           "messages": [{"role": "user", "content": user}],
                           "output_config": {"effort": "medium" if day else "low",
                                             "format": {"type": "json_schema",
                                                        "schema": LONG_SCHEMA if day else HOUR_SCHEMA}}}}

    def build(self, npc, rec, gt, kind, since):
        """One NPC's request, or None when nothing new happened to it (no money spent on nothing)."""
        name = rec.get("name") or npc
        long_term = self.mind.long_term(npc)
        if kind == "hour":
            events = self.events_since(npc, since, 20)
            if not events:
                return None
            goals = [r[0] for r in self.mem.db.execute("SELECT kind FROM goals WHERE npc=?", (npc,)).fetchall()]
            return self.request(npc, kind, hour_prompt(name, rec, events, self.people_of(npc, rec, gt),
                                                       self.promises_of(npc), goals, long_term))
        events = self.events_since(npc, since, 30)
        notes = [r[0] for r in self.mem.db.execute(
            "SELECT text FROM notes WHERE npc=? AND who IS NULL AND gt>? ORDER BY gt LIMIT 30", (npc, since))]
        if not events and not notes:
            return None
        places = [{"key": k, "kinds": kinds, "note": (", %d bad trips" % bad) if bad else ""}
                  for k, kinds, bad in self.mem.db.execute(
                      "SELECT key, kinds, bad_trips FROM places WHERE npc=? ORDER BY seen_gt DESC LIMIT 8", (npc,))]
        return self.request(npc, kind, review_prompt(name, rec, events, notes, self.people_of(npc, rec, gt),
                                                     self.promises_of(npc), places, long_term))

    def submit(self, kind, gt):
        since = self.since(kind, gt, 24 if kind == "day" else 1)
        reqs = []
        for npc in self.mem.npcs(alive_only=True):
            row = self.mem.npc(npc)
            r = self.build(npc, (row or {}).get("rec") or {}, gt, kind, since)
            if r is not None:
                reqs.append(r)
        stamp = "%s-%d" % (kind, int(self.now()))
        if not reqs:
            self.mark("none-" + stamp, kind, gt, "ended")
            return None
        model = reqs[0]["params"]["model"]
        est = sum(ai_budget.cost(model, self.EST[kind], batch=True) for _ in reqs)
        ok, why = self.claude.ledger.allow("diary", model, est, batch=True)
        if not ok:
            self.mark("skipped-" + stamp, kind, gt, "skipped: " + why)
            log.info("living diary: %s run skipped (%s)", kind, why)
            return None
        try:
            b = self.batch_client().messages.batches.create(requests=reqs)
        except Exception as e:           # the SDK's errors; never stop the loop for the diary
            # its next try waits a whole run's gap (due() counts from this row), over the same window (gt = since):
            # before 11-27 nothing was marked and every 0.5 s loop turn rebuilt every prompt and tried again,
            # on the main thread (engine audit 11-27)
            self.mark("failed-" + stamp, kind, since, "failed")
            log.warning("diary batch not sent (tried again in a run's time): %s", e)
            return None
        self.mark(b.id, kind, gt, "sent")
        log.info("living diary: %s sent for %d NPCs (about $%.3f)",
                 "the long-term review" if kind == "day" else "the hourly thinking-over", len(reqs), est)
        return b.id

    BATCH_TIMEOUT_S = 30     # these calls run on the engine's main loop: never the SDK's 10 minutes and 2 retries

    def batch_client(self):
        c = self.claude.client()
        w = getattr(c, "with_options", None)
        return w(timeout=self.BATCH_TIMEOUT_S, max_retries=0) if w is not None else c

    def collect(self, gt):
        for bid, kind, bgt in self.mem.db.execute(
                "SELECT id, kind, gt FROM diary_batches WHERE state='sent'").fetchall():
            try:
                b = self.batch_client().messages.batches.retrieve(bid)
                if b.processing_status != "ended":
                    continue
                results = list(self.batch_client().messages.batches.results(bid))
            except Exception as e:
                log.warning("diary batch %s: %s", bid, e)
                continue
            n = 0
            for r in results:
                if r.result.type != "succeeded":
                    continue
                msg = r.result.message
                npc, k = r.custom_id.split("|", 1)
                model = getattr(msg, "model", None) or self.s["diary_model"]
                self.claude.ledger.record("diary", model, ai_budget.usage_of(msg), batch=True)
                if getattr(msg, "stop_reason", None) == "refusal":
                    continue
                data = parse_json(text_of(msg))
                if data is not None:
                    self.apply(npc, k, data, gt, bgt if bgt is not None else gt)
                    n += 1
            self.mem.db.execute("UPDATE diary_batches SET state='ended' WHERE id=?", (bid,))
            self.mem.db.commit()
            log.info("living diary: %s back, %d NPCs", "long-term review" if kind == "day" else "hourly", n)

    def apply(self, npc, kind, data, gt, asked_gt):
        """Short-term thoughts lean its next choices; the review becomes its long-term memory (mind.long_memory)."""
        real = self.now()
        if kind == "hour":
            line = short(data.get("diary"), 200)
            if line:
                self.mem.add_note(npc, None, gt, "On my mind: " + line, imp=0.5)
                if self.send_fact:
                    self.send_fact(npc, "diary", line, None)
            for t in data.get("trust") or []:
                w = {"up": 4, "down": -4}.get(t.get("change"), 0)
                if w and t.get("who"):
                    self.mind.add_evidence(npc, t["who"][:64], w, "thought it over", gt, "diary")
            for w in (data.get("worries") or [])[:3]:
                self.mem.add_note(npc, None, gt, "Worried: " + short(w, 120), imp=0.4)
            nxt = (data.get("next") or [])[:3]
            if nxt:
                self.mem.db.execute("DELETE FROM goals WHERE npc=? AND kind LIKE 'plan:%'", (npc,))
            for p in nxt:
                self.mind.set_goal(npc, "plan:" + p["do"], gt, gt + 24 * 3600, (p.get("who") or "")[:64])
        elif kind == "day":
            for m in (data.get("memories") or [])[:5]:
                text = short(m.get("text"), 160)
                if text:
                    self.mind.add_lasting(npc, text, gt, real)
                    self.mem.add_note(npc, None, gt, "I won't forget: " + text, imp=0.95)
            if data.get("lessons") is not None:
                lessons = []
                for l in data["lessons"][:8]:
                    if l.get("text") and l.get("about") in ("place", "person", "self", "world") and \
                            l.get("sign") in ("good", "bad"):
                        lessons.append({"text": short(l["text"], 120), "about": l["about"],
                                        "ref": str(l.get("ref") or "")[:64], "sign": l["sign"],
                                        "when": l["when"] if l.get("when") in ("day", "night", "any") else "any"})
                self.mind.set_lessons(npc, lessons, gt, real)
            if data.get("people") is not None:
                self.mem.db.execute("DELETE FROM evidence WHERE npc=? AND src='review'", (npc,))
                for p in data["people"]:
                    w = FEEL_W.get(p.get("feel"), 0)
                    if w and p.get("who"):
                        self.mind.add_evidence(npc, p["who"][:64], w, short(p.get("why") or "how I see them", 32),
                                               gt, "review")
            if data.get("story"):
                self.mind.set_long(npc, "story", short(data["story"], 300), gt, real)
            if data.get("goal"):
                self.mind.set_long(npc, "goal", short(data["goal"], 160), gt, real)
                self.mem.add_note(npc, None, gt, "What I want now: " + short(data["goal"], 160), imp=0.7)
            choice = data.get("big_choice")
            if choice and choice not in ("stay", "none"):
                self.mind.set_goal(npc, "big:" + choice, gt, gt + 7 * 86400, short(data.get("why"), 64))
            # like sleep: the hourly thoughts it just sorted out fade (what mattered lives on above)
            self.mem.db.execute("DELETE FROM notes WHERE npc=? AND who IS NULL AND gt<=? AND imp<0.7 AND "
                                "(text LIKE 'On my mind: %' OR text LIKE 'Worried: %')", (npc, asked_gt))
        self.mem.db.execute("INSERT OR IGNORE INTO diary_days (npc, day, kind) VALUES (?, ?, ?)",
                            (npc, int(gt // 86400), kind))
        self.mem.db.commit()
