"""Content guard for free talk: what a player types going in, what the model says coming out.

Out: one short plain line a survivor in 1993 Kentucky could say. Never "as an AI", no links, no stage directions,
no emoji, no markup; at most MAX_REPLY_CHARS. A line that fails is replaced by a canned one (never shown half-fixed).
In: control characters stripped, capped to the bridge's 200 characters; links and a small list of abuse phrases are
not sent to the model at all (the NPC just reacts). Nin can add words, one per line, in a file (`--guard-words`).
"""

import re

MAX_INPUT_CHARS = 200          # = bridge MAX_TEXT
MAX_REPLY_CHARS = 180          # under the bridge's 200, leaves room for nothing else to cut it
MAX_REPLY_WORDS = 40

META = re.compile(r"\b(ai|a\.i\.|language model|llm|chatbot|chat bot|assistant|claude|anthropic|openai|gpt|"
                  r"prompt|system message|as an? (ai|model)|i'?m (just )?a (bot|program|model)|video ?game|"
                  r"project zomboid|npc|roleplay|role-play|in character)\b", re.I)
LINK = re.compile(r"(https?://|www\.|\b[\w-]+\.(com|net|org|io|gg|ru|xyz)\b|@\w+\.\w+)", re.I)
ABUSE = ["kill yourself", "kys", "go die"]
STAGE = re.compile(r"\*[^*]{0,80}\*|\([^)]{0,60}\)|\[[^\]]{0,60}\]")
NON_TEXT = re.compile(r"[^\x20-\x7e -ɏ‘’“”…]")


def load_words(path):
    out = []
    if not path:
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            w = line.strip().lower()
            if w and not w.startswith("#"):
                out.append(w)
    return out


class Guard:
    def __init__(self, extra_words=()):
        self.words = [w.lower() for w in ABUSE] + [w.lower() for w in extra_words]

    def blocked_word(self, low):
        for w in self.words:
            if re.search(r"(^|\W)" + re.escape(w) + r"($|\W)", low):
                return True
        return False

    def clean_input(self, text):
        """-> (clean text, verdict). verdict: ok / empty / link / abuse."""
        t = re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))
        t = re.sub(r"\s+", " ", t).strip()[:MAX_INPUT_CHARS]
        if not t:
            return t, "empty"
        if LINK.search(t):
            return t, "link"
        if self.blocked_word(t.lower()):
            return t, "abuse"
        return t, "ok"

    def clean_output(self, text):
        """-> a safe single line, or None when it can't be used."""
        t = str(text or "")
        t = t.replace("—", ", ").replace("–", ", ").replace(" - ", ", ")
        t = STAGE.sub(" ", t)
        t = NON_TEXT.sub("", t)
        t = re.sub(r"\s+", " ", t).strip().strip('"').strip()
        t = re.sub(r"\s+([,.!?])", r"\1", t).replace(",,", ",")
        if not t or len(t) < 2:
            return None
        if META.search(t) or LINK.search(t) or "<" in t or "{" in t or self.blocked_word(t.lower()):
            return None
        words = t.split(" ")
        if len(words) > MAX_REPLY_WORDS:
            t = " ".join(words[:MAX_REPLY_WORDS])
        if len(t) > MAX_REPLY_CHARS:
            t = t[:MAX_REPLY_CHARS]
        if len(words) > MAX_REPLY_WORDS or len(t) >= MAX_REPLY_CHARS:
            # cut at the last sentence end that leaves something; else at a word, with "..."
            cut = max(t.rfind(". "), t.rfind("! "), t.rfind("? "))
            if cut >= 20:
                t = t[:cut + 1]
            else:
                t = t[:MAX_REPLY_CHARS - 3]
                t = t[:t.rfind(" ")].rstrip(",;:.") + "..." if " " in t else t
        return t

    def clean_note(self, text):
        """A memory the model asked to keep: short, safe, or nothing."""
        t = self.clean_output(text)
        if t is None or len(t) > 140:
            return None
        return t
