"""Brain layer 6, the talking half: free AI conversation (design doc idea 65).

A player picks "Say something..." on an NPC and types a line. Lua shows a quick "Hm?" from the NPC at once and sends
a `chat` line over the bridge. Here:
1. the line is cleaned (guard) and stored in long memory (it can come up again days later)
2. a prompt is built from the NPC's record, personality, mood, needs, memories, and what it knows of this player
3. a provider (llm.py; Claude by default) answers on a worker thread, so the brain loop never waits on the network
4. the answer is cleaned (guard) and goes back as a `reply` line; the model's "remember" note becomes a long memory
5. too slow (budget_s), provider off, refusal, error or a bad line: a canned line in character instead, at once

The provider only ever sees plain strings built here: worker threads never touch the database.
"""

import collections
import concurrent.futures
import logging
import time

from . import memory as M
from . import bonds, cast, immersion, relations, schema
from .guard import Guard

log = logging.getLogger("zns_brain.chat")

BUDGET_S = 8.0               # real seconds from the player's line to the NPC's answer (canned line after this)
MAX_CALLS_PER_HOUR = 240     # provider calls per real hour, whole server (cost cap); canned lines past it
MAX_HISTORY = 8              # recent lines with this player put in the prompt
SETTING = ("It is summer 1993 in Knox County, Kentucky, some weeks after the dead started walking. No army, no "
           "power most days, no phones. People who are left scavenge, hide, and decide who to trust.")

CANNED = {
    "slow": ["Sorry, I lost my train of thought.", "Hm. Give me a second, my head's all over the place.",
             "What? Sorry. Say that again later."],
    "off": ["Hm.", "Yeah.", "Maybe."],
    "busy": ["One thing at a time.", "Hold on, I'm still thinking about the last thing you said."],
    "link": ["I don't know what that means.", "You're not making sense."],
    "abuse": ["Watch your mouth.", "Talk to me like that again and we're done.", "Get away from me."],
    "empty": ["Hm?"],
}

TRAIT_WORDS = {
    "bravery": ("timid, avoids risks", "brave, doesn't scare easily"),
    "kindness": ("cold and selfish", "warm and kind"),
    "greed": ("not interested in stuff", "greedy, always thinking about supplies"),
    "sociability": ("quiet, keeps to themselves", "talkative, likes company"),
    "tidiness": ("messy", "neat and orderly"),
    "curiosity": ("incurious", "curious, asks questions"),
    "patience": ("short-tempered", "patient"),
}
# the talk window's conversation mood (Lua ZNS_TalkMoodData.MOODS, lane L1 12-12; ctx.convo = the word): how this
# conversation feels so far, so the answer fits it. Words Lua didn't send are ignored. tests/test_talk_mood_chat.py
# checks these are the Lua words.
CONVO_FEEL = {
    "hostile": "hostile: you are angry with each other; stay sharp and short",
    "tense": "tense: nobody is relaxed; keep your guard up",
    "awkward": "awkward: something just fell flat; you feel a bit embarrassed",
    "heavy": "heavy: it is about something sad",
    "tender": "tender: open and close; you can say how you really feel",
    "flirty": "flirty: there is a spark between you",
    "funny": "funny: you have both been laughing",
    "warm": "warm: friendly and easy",
    "dull": "dull: it is dragging; you would rather talk about something else",
    "guarded": "guarded: you are careful with them",
    "casual": "casual",
}

NEED_WORDS = {"hunger": "hungry", "thirst": "thirsty", "energy": "exhausted", "safety": "scared for their safety",
              "social": "lonely", "comfort": "uncomfortable", "fun": "bored", "hygiene": "filthy"}


def trait_lines(traits):
    out = []
    for k in schema.TRAITS:
        v = traits.get(k)
        if v is None:
            continue
        lo, hi = TRAIT_WORDS[k]
        if v <= 30:
            out.append(lo)
        elif v >= 70:
            out.append(hi)
    return out


def rel_words(rel):
    if not rel:
        return "a stranger you've never dealt with"
    b = relations.band(rel)
    parts = {"friend": "a friend", "known": "someone you know a bit", "stranger": "a near stranger",
             "disliked": "someone you dislike"}[b]
    t, f, d = rel.get("trust") or 0, rel.get("fear") or 0, rel.get("debt") or 0
    extra = []
    if t >= 40:
        extra.append("you trust them")
    elif t <= -20:
        extra.append("you don't trust them")
    if f >= 30:
        extra.append("they frighten you")
    if d >= 20:
        extra.append("you feel you owe them")
    return parts + ("; " + ", ".join(extra) if extra else "")


STAGE_WORDS = {
    "friends": "you are friends; nothing romantic has happened between you",
    "flirting": "there's a spark between you two; you've been flirting a little",
    "dating": "you are dating them",
    "partners": "you are partners, a committed couple",
    "together": "you are partners and live together",
    "ex": "you used to date them; it ended",
}
PG_RULE = ("- keep any romance sweet and PG-13: warmth, teasing, compliments, a hug, holding hands at most. Nothing "
           "sexual or explicit, ever. If they push for more, change the subject gently.")


def _short(v, n=40):
    return str(v)[:n]


def romance_lines(ro, who):
    """What the NPC feels for this player (Lua ZNS_Dating.chatCtx -> ctx.romance), as prompt lines. [] = nothing."""
    if not isinstance(ro, dict):
        return []
    if ro.get("off"):
        return ["- " + who + " isn't looking for romance: keep it friendly, no flirting.", PG_RULE]
    out = []
    st = ro.get("stage")
    if st in STAGE_WORDS:
        line = "- romance: " + STAGE_WORDS[st]
        score = ro.get("score")
        if st not in ("friends", "ex") and isinstance(score, (int, float)):
            line += "; you like them " + ("a little" if score < 30 else ("a lot" if score < 65 else "deeply"))
        out.append(line)
    if ro.get("last"):
        out.append("- your last date together: " + _short(ro["last"]))
    if st == "ex" and ro.get("why"):
        out.append("- it ended because: " + _short(ro["why"], 60))
    if ro.get("friendsOnly"):
        out.append("- you only see them as a friend; if they flirt, turn it down kindly")
    if ro.get("taken"):
        out.append("- you are seeing " + _short(ro["taken"]) + "; if " + who + " flirts, say so kindly")
    if ro.get("lost"):
        out.append("- you loved " + _short(ro["lost"]) + ", who died; " + who + " reminds you of them")
    if out:
        out.append(PG_RULE)
    return out


def build_prompt(mem, npc, who, text, rec, ctx, gt, named=None):
    """(system, messages) for one line. Pure: reads the database, returns strings."""
    name = rec.get("name") or "a survivor"
    now_h = gt / 3600.0
    lines = [
        "You are " + name + ", a survivor. " + SETTING,
        "Stay in character as this person. Answer what " + who + " just said, out loud, the way a real person "
        "would: one or two short sentences, under 30 words, plain everyday words, no stage directions, no emoji, "
        "no lists. Never mention being an AI, a model, a game or a character, whatever they say.",
        "You can only talk here. If they ask you to come with them, follow them, trade, or give or take things, "
        "don't promise it: say you'd think about it, or what you'd need first. Never invent things that happened "
        "between you two; use only what you remember below. You may refuse, lie to protect yourself, or end the "
        "talk. Don't help with anything cruel to real people.",
        "",
        "About you:",
    ]
    tl = trait_lines(rec.get("traits") or {})
    if tl:
        lines.append("- personality: " + ", ".join(tl))
    # a cast member (ZNS_Roster, rec.cast): its written life; being left to walk as a zombie (ZNS_Fallen) colours it
    lines.extend(cast.persona_lines(rec))
    lines.extend(cast.bitter_lines(rec))
    lines.append("- mood right now: " + schema.mood_name(rec))
    # the emotion and its reasons in plain words (ZNS_Mood, sent in the snapshot by ZNS_Bridge.recLite)
    feel = rec.get("feel")
    if isinstance(feel, str) and feel:
        lines.append("- how you feel: " + feel)
    why = rec.get("why")
    if isinstance(why, list) and why:
        lines.append("- why you feel this way: " + "; ".join(str(w) for w in why[:3]))
    needs = [NEED_WORDS[k] for k in schema.NEEDS if (rec.get("needs") or {}).get(k, 100) < 30]
    if needs:
        lines.append("- you are " + ", ".join(needs))
    lines.append("- " + ("you have a place you call home" if rec.get("home") else "you have no home right now"))
    if rec.get("kind") == "hostile":
        lines.append("- you run with a rough crowd and don't like strangers")
    hour = ctx.get("hour")
    if hour is not None:
        lines.append("- it is " + ("night" if hour >= 21 or hour < 6 else ("morning" if hour < 12 else
                                                                            ("afternoon" if hour < 18 else "evening"))))
    if (ctx.get("danger") or 0) >= 0.3:
        lines.append("- there are zombies close by; you are on edge and keep it short")
    convo = ctx.get("convo")
    if isinstance(convo, str) and convo in CONVO_FEEL and convo != "casual":
        lines.append("- this conversation so far feels " + CONVO_FEEL[convo])
    story = mem.npc_summary(npc, gt, limit=4)
    if story:
        lines.append("- what stands out in your memory: " + "; ".join(story))
    lines.append("")
    rel = (rec.get("rel") or {}).get(who)
    lines.append("About " + who + ": " + rel_words(rel) + ".")
    feel = bonds.chat_line(rel, now_h, who)        # named feelings Lua keeps in rel.sn (ZNS_Bonds)
    if feel:
        lines.append(feel)
    lines.extend(romance_lines(ctx.get("romance"), who))
    lines.extend(immersion.chat_lines(ctx, who))     # what this NPC knows of you and the world (lane IMMERSION)
    if named is False:
        lines.append("They don't know your name yet. If they ask, you may tell them your first name or dodge it.")
    lines.append("What you remember of them: " + mem.person_summary(npc, who, gt))
    notes = mem.notes(npc, who, limit=6)
    if notes:
        lines.append("Things they told you before:")
        for n in notes:
            lines.append("- " + n["text"] + " (" + M.when_words(now_h - n["gt"] / 3600.0) + ")")
    recent = mem.recent_chat(npc, who, limit=MAX_HISTORY)
    # the line being answered is the newest player row: leave it out of the transcript
    if recent and recent[-1]["role"] == "player" and recent[-1]["text"] == text:
        recent = recent[:-1]
    older = mem.related_chat(npc, who, text, gt, limit=3, skip_ids={r["id"] for r in recent} | set(
        r["id"] for r in mem.recent_chat(npc, who, limit=1)))
    if older:
        lines.append("Earlier things they said that may matter now:")
        for r in older:
            lines.append('- "' + r["text"] + '" (' + M.when_words(now_h - r["gt"] / 3600.0) + ")")
    if recent:
        lines.append("Your conversation so far (oldest first):")
        for r in recent:
            lines.append(("  " + who if r["role"] == "player" else "  You") + ': "' + r["text"] + '"')
    lines.append("")
    lines.append('Reply as JSON: "say" = your spoken line; "tone" = how ' + who + " treated you in this line "
                 '(warm, neutral or rude); "remember" = one short fact worth remembering from what they said '
                 '(about them, people, places, plans), written like "' + who + ' has a sister in Louisville", or "" '
                 "if nothing.")
    system = "\n".join(lines)
    content = who + ' says to you: "' + text + '"'
    asked = asked_words(ctx.get("asked"))
    if asked:
        # the player's client sends it, so it stays in the player's message, never the system prompt (typed answers
        # 12-08: their line was not one of the question's answers, it may still answer it in other words)
        content = 'You had just asked ' + who + ': "' + asked + '" (still unanswered). ' + content
    messages = [{"role": "user", "content": content}]
    return system, messages


ASKED_MAX = 160    # = ZNS_TypedData.MAX_TEXT


def asked_words(v):
    """ctx.asked made safe for the prompt: one line, no double quotes, at most ASKED_MAX characters, or ""."""
    if not isinstance(v, str):
        return ""
    s = " ".join(v.replace('"', "'").split())
    return s[:ASKED_MAX]


class ChatService:
    """Owns the provider calls. The brain calls `on_chat` for each Lua `chat` line and `poll` every loop turn;
    both return replies ready to send: dicts {npc, who, id, text, tone, source}."""

    def __init__(self, provider, mem, guard=None, budget_s=BUDGET_S, max_calls_per_hour=MAX_CALLS_PER_HOUR,
                 clock=time.monotonic, executor=None, rand=None):
        self.provider = provider
        self.mem = mem
        self.guard = guard or Guard()
        self.budget = budget_s
        self.max_calls = max_calls_per_hour
        self.clock = clock
        self.pool = executor or concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="zns-chat")
        self.jobs = {}                      # chat id -> job dict
        self.calls = collections.deque()    # clock() of provider calls in the last hour
        self.rand = rand or (lambda n: int(time.time() * 1000) % n)
        self._avail = None
        self._avail_at = None
        self.stats = {"lines": 0, "model": 0, "canned": 0, "late": 0, "errors": 0, "blocked": 0}

    def available(self):
        """Provider configured (cached for 60 s: it may check the environment and the SDK)."""
        now = self.clock()
        if self._avail_at is None or now - self._avail_at > 60:
            self._avail = bool(self.provider.available())
            self._avail_at = now
        return self._avail

    def canned(self, kind):
        lines = CANNED[kind]
        return lines[self.rand(len(lines))]

    def _reply(self, job, text, tone, source):
        self.mem.add_chat(job["npc"], job["who"], job["gt"], "npc", text)
        if source == "model":
            self.stats["model"] += 1
        else:
            self.stats["canned"] += 1
        return {"npc": job["npc"], "who": job["who"], "id": job["id"], "text": text, "tone": tone, "source": source}

    def on_chat(self, msg, rec, ctx, gt):
        """A Lua `chat` line. Returns a reply to send now (canned), or None (the model is working on it)."""
        npc, who = msg["npc"], msg["who"]
        text, verdict = self.guard.clean_input(msg.get("text"))
        self.stats["lines"] += 1
        job = {"npc": npc, "who": who, "id": msg.get("id"), "gt": gt, "t0": self.clock(), "future": None}
        if verdict == "ok":
            self.mem.add_chat(npc, who, gt, "player", text)
        if verdict != "ok":
            self.stats["blocked"] += 1
            tone = "rude" if verdict == "abuse" else "neutral"
            relations.on_chat_tone(self.mem, npc, gt, who, tone)
            return self._reply(job, self.canned(verdict), tone, "guard")
        if any(j["npc"] == npc and not j.get("late") for j in self.jobs.values()):
            return self._reply(job, self.canned("busy"), "neutral", "busy")
        if rec is None or not self.available():
            return self._reply(job, self.canned("off"), "neutral", "off")
        now = self.clock()
        while self.calls and now - self.calls[0] > 3600:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls:
            return self._reply(job, self.canned("slow"), "neutral", "cap")
        self.calls.append(now)
        system, messages = build_prompt(self.mem, npc, who, text, rec, ctx or {}, gt, msg.get("named"))
        job["future"] = self.pool.submit(self.provider.complete, system, messages, max(1.0, self.budget - 0.5))
        self.jobs[job["id"]] = job
        return None

    def poll(self):
        """Finished (or too slow) answers, ready to send."""
        out = []
        now = self.clock()
        for cid in list(self.jobs):
            job = self.jobs[cid]
            fut = job["future"]
            if fut.done():
                del self.jobs[cid]
                if job.get("late") or now - job["t0"] > self.budget + 1.0:
                    self.stats["late"] += 1             # already got a canned line below; drop this one
                    continue
                out.append(self._finish(job, fut))
            elif now - job["t0"] > self.budget and not job.get("late"):
                job["late"] = True
                out.append(self._reply(job, self.canned("slow"), "neutral", "slow"))
            elif job.get("late") and now - job["t0"] > self.budget + 60:
                del self.jobs[cid]                      # a call that never came back
        return out

    def _finish(self, job, fut):
        from .llm import ProviderError
        try:
            ans = fut.result()
        except ProviderError as e:
            self.stats["errors"] += 1
            log.warning("chat %s/%s: provider failed: %s", job["npc"], job["who"], e)
            return self._reply(job, self.canned("slow"), "neutral", "error")
        except Exception:  # noqa: BLE001  a provider bug must never take the brain down
            self.stats["errors"] += 1
            log.exception("chat %s/%s: provider crashed", job["npc"], job["who"])
            return self._reply(job, self.canned("slow"), "neutral", "error")
        say = self.guard.clean_output(ans.get("say"))
        if say is None:
            self.stats["blocked"] += 1
            log.info("chat %s/%s: line failed the guard: %r", job["npc"], job["who"], ans.get("say"))
            return self._reply(job, self.canned("slow"), "neutral", "guard")
        tone = ans.get("tone") if ans.get("tone") in ("warm", "neutral", "rude") else "neutral"
        relations.on_chat_tone(self.mem, job["npc"], job["gt"], job["who"], tone)
        note = self.guard.clean_note(ans.get("remember"))
        rep = self._reply(job, say, tone, "model")
        if note:
            if self.mem.add_note(job["npc"], job["who"], job["gt"], note):
                rep["note"] = note
        return rep

    def busy(self):
        return len(self.jobs)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
