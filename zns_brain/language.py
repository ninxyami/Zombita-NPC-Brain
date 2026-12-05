"""The light language layer (layer 2 of docs/PYTHON_THINKS_PLAN_2026-11-03.md section 4): typed talk without a model.

Pure Python and SQLite's built-in text search (FTS5): nothing to download, nothing to host. It understands a few
things the Lua matcher (ZNS_TalkTyped, D3) can't, because they need memory:
- something you tell it about yourself ("my dog is called Rex", "I live by the river") -> a note it remembers
- a memory question ("do you remember my dog?", "what's my dog's name?") -> found in its notes, or not
- a request ("can you bring me antibiotics by tomorrow?") -> yes (a promise it plans for, mind.py) or no, by how much it
  trusts you, what it is and whether it can
- the tone of the line (warm / neutral / rude) -> a deed in Lua
Everything else goes back to the Lua matcher (reply `fallback`), which answers from Nin's dialogue lines. Its own
answers are Nin's lines too: a situation key (chat.noted, chat.remember.yes, chat.promise.yes...) with small values.
"""

import re

WARM = {"thanks", "thank", "please", "friend", "love", "appreciate", "sorry", "kind", "nice", "safe", "glad", "care",
        "help you", "good job", "well done", "brave"}
RUDE = {"idiot", "stupid", "shut up", "useless", "hate you", "moron", "dumb", "loser", "go away", "get lost", "die",
        "worthless", "pathetic", "freak"}
# what it may be asked to bring, by the word a player uses -> (kind, the word it says back)
ITEMS = {
    "antibiotic": ("meds", "antibiotics"), "antibiotics": ("meds", "antibiotics"), "pills": ("meds", "pills"),
    "painkillers": ("meds", "painkillers"), "medicine": ("meds", "medicine"), "meds": ("meds", "medicine"),
    "bandage": ("meds", "bandages"), "bandages": ("meds", "bandages"), "disinfectant": ("meds", "disinfectant"),
    "food": ("food", "food"), "beans": ("food", "beans"), "can": ("food", "a can"), "cans": ("food", "cans"),
    "canned food": ("food", "canned food"), "water": ("water", "water"), "bottle of water": ("water", "water"),
    "nails": ("tools", "nails"), "planks": ("tools", "planks"), "hammer": ("tools", "a hammer"),
    "saw": ("tools", "a saw"), "batteries": ("tools", "batteries"), "battery": ("tools", "a battery"),
    "gas": ("fuel", "gas"), "fuel": ("fuel", "fuel"), "petrol": ("fuel", "gas"), "seeds": ("food", "seeds"),
    "ammo": ("weapons", "ammo"), "bullets": ("weapons", "bullets"), "rope": ("tools", "rope"),
}
NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "a few": 3}
STOP = {"the", "a", "an", "my", "your", "is", "was", "are", "do", "you", "i", "me", "of", "to", "and", "it", "what",
        "whats", "what's", "remember", "name", "called", "named", "about"}

TELL = [
    re.compile(r"\bmy (?P<what>[a-z][a-z ]{1,24}?)(?:'s| is| was)? (?:called|named) (?P<name>[a-z][a-z'-]{1,24})"),
    re.compile(r"\bi have an? (?P<what>[a-z][a-z ]{1,24}?) (?:called|named) (?P<name>[a-z][a-z'-]{1,24})"),
    re.compile(r"\bmy name is (?P<name>[a-z][a-z'-]{1,24})"),
    re.compile(r"\bi (?:live|stay) (?P<where>(?:in|at|by|near|on) [a-z0-9 ,'-]{2,40})"),
    re.compile(r"\bi(?:'m| am) looking for (?P<looking>[a-z0-9 '-]{2,40})"),
]
ASK_MEMORY = [
    re.compile(r"\b(?:do you |you )?remember (?:my |me|what|who|the )?(?P<what>[a-z][a-z ]{0,24})"),
    re.compile(r"\bwhat(?:'s| is|s) my (?P<what>[a-z][a-z ]{1,24}?)(?:'s)? (?:name|called)"),
    re.compile(r"\bwhat did i (?:tell|say to) you about (?:my )?(?P<what>[a-z][a-z ]{1,24})"),
]
REQUEST = re.compile(
    r"\b(?:can|could|would|will) you (?:please )?(?:bring|get|find|fetch|grab) (?:me |us )?"
    r"(?:some |any |a |an |(?P<n>\d+|one|two|three|four|five|six|seven|a few) )?(?P<item>[a-z][a-z ]{1,24}?)"
    r"(?P<when> by tomorrow| tomorrow| tonight| today| in (?P<days>\d+|one|two|three|a few) days?| this week|$|[ ?.!,])")


def clean(text):
    t = (text or "").lower()
    t = re.sub(r"[^a-z0-9 ,.?!'-]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tone_of(t):
    # whole words, like the warm list: "soldier", "studied the bodies" and "diesel" aren't rude, and "my brother
    # died" was punished as rude before 11-27 (sweep 11-20 #15; engine audit 11-27)
    if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in RUDE):
        return "rude"
    if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in WARM):
        return "warm"
    return "neutral"


def item_of(phrase):
    p = phrase.strip()
    if p in ITEMS:
        return ITEMS[p]
    for word in sorted(ITEMS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(word) + r"\b", p):
            return ITEMS[word]
    return None


def due_hours(m, hour):
    when = (m.group("when") or "").strip()
    if when in ("tonight", "today"):
        return max(2, (21 - (hour or 12)) % 24)
    if when in ("tomorrow", "by tomorrow"):
        return 24
    if when == "this week":
        return 24 * 5
    days = m.group("days")
    if days:
        n = int(days) if days.isdigit() else NUMBER_WORDS.get(days, 2)
        return 24 * max(1, min(n, 7))
    return 48


def understand(text, hour=None):
    """What a typed line is about: {"intent": tell / remember / request / other, ...details, "tone"}."""
    t = clean(text)
    out = {"tone": tone_of(t), "intent": "other"}
    m = REQUEST.search(t)
    if m:
        item = item_of(m.group("item"))
        out.update(intent="request", item=item, phrase=m.group("item").strip(), due_h=due_hours(m, hour))
        return out
    for rx in ASK_MEMORY:
        m = rx.search(t)
        if m:
            words = [w for w in re.findall(r"[a-z]+", m.group("what")) if w not in STOP]
            if words:
                out.update(intent="remember", words=words[:3])
                return out
    for rx in TELL:
        m = rx.search(t)
        if m:
            g = m.groupdict()
            if g.get("name") and g.get("what"):
                out.update(intent="tell", note="has a %s called %s" % (g["what"].strip(), g["name"].capitalize()),
                           thing=g["name"].capitalize(), words=[w for w in g["what"].split() if w not in STOP])
            elif g.get("name"):
                out.update(intent="tell", note="is called %s" % g["name"].capitalize(), thing=g["name"].capitalize(),
                           words=["name"])
            elif g.get("where"):
                out.update(intent="tell", note="lives %s" % g["where"].strip(), thing=g["where"].strip()[:40],
                           words=[w for w in g["where"].split() if w not in STOP][:3])
            else:
                out.update(intent="tell", note="is looking for %s" % g["looking"].strip(),
                           thing=g["looking"].strip()[:40], words=[w for w in g["looking"].split() if w not in STOP][:3])
            return out
    return out


class Language:
    """Typed talk with no model: notes, memory search (FTS5), requests into promises, tone."""

    def __init__(self, mem, mind=None):
        self.mem = mem
        self.mind = mind
        self.db = mem.db
        self.fts = True
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS heard_fts USING fts5(npc UNINDEXED, who UNINDEXED, "
                            "note, thing UNINDEXED, gt UNINDEXED)")
        except Exception:            # a Python built without FTS5: plain LIKE search instead
            self.fts = False
            self.db.execute("CREATE TABLE IF NOT EXISTS heard_fts (npc TEXT, who TEXT, note TEXT, thing TEXT, gt REAL)")
        self.db.commit()

    def remember_note(self, npc, who, note, thing, gt):
        self.db.execute("INSERT INTO heard_fts (npc, who, note, thing, gt) VALUES (?, ?, ?, ?, ?)",
                        (npc, who, note, thing, gt))
        self.db.commit()
        self.mem.add_note(npc, who, gt, "%s %s" % (who, note))

    def recall(self, npc, who, words):
        """The newest note from this person matching the words: (note, thing) or None."""
        words = [w for w in words if re.fullmatch(r"[a-z]+", w)]
        if not words:
            return None
        if self.fts:
            q = " OR ".join(words)
            row = self.db.execute("SELECT note, thing FROM heard_fts WHERE heard_fts MATCH ? AND npc=? AND who=? "
                                  "ORDER BY gt DESC LIMIT 1", ("note: " + q if len(words) == 1 else
                                                               "note: (" + q + ")", npc, who)).fetchone()
        else:
            row = None
            for w in words:
                row = self.db.execute("SELECT note, thing FROM heard_fts WHERE npc=? AND who=? AND note LIKE ? "
                                      "ORDER BY gt DESC LIMIT 1", (npc, who, "%" + w + "%")).fetchone()
                if row:
                    break
        return (row[0], row[1]) if row else None

    def answer(self, npc, who, text, rec, ctx, gt):
        """A reply: {"key", "vars"?} (one of Nin's lines), or {"fallback": True} (the Lua matcher answers); always
        with "tone". Side effects: notes, promises, evidence (mind.py)."""
        u = understand(text, (ctx or {}).get("hour"))
        tone = u["tone"]
        rep = {"tone": tone, "intent": u["intent"]}
        if self.mind is not None and tone != "neutral":
            self.mind.add_evidence(npc, who, 2 if tone == "warm" else -3, "talked " + tone, gt, "heard")
        if u["intent"] == "tell":
            self.remember_note(npc, who, u["note"], u["thing"], gt)
            rep.update(key="chat.noted", vars={"thing": u["thing"]})
            return rep
        if u["intent"] == "remember":
            found = self.recall(npc, who, u["words"])
            if found:
                rep.update(key="chat.remember.yes", vars={"thing": found[1]})
            else:
                rep.update(key="chat.remember.no")
            return rep
        if u["intent"] == "request":
            return self.request(npc, who, u, rec, gt, rep)
        rep["fallback"] = True
        return rep

    def request(self, npc, who, u, rec, gt, rep):
        item = u["item"]
        if item is None:
            rep.update(key="chat.promise.unknown", vars={"thing": u["phrase"][:40]})
            return rep
        kind, word = item
        trust, sure, _ = self.mind.opinion(npc, who, gt, rec) if self.mind else (0, 0, None)
        open_mine = len(self.mind.promises(npc, mine=True)) if self.mind else 0
        needs = (rec or {}).get("needs") or {}
        desperate = min(needs.get("hunger", 100), needs.get("thirst", 100)) < 20
        if trust < -0.15:
            rep.update(key="chat.promise.distrust", vars={"thing": word})
        elif desperate or open_mine >= 2 or kind in ("weapons",) and trust < 0.4:
            rep.update(key="chat.promise.no", vars={"thing": word})
        else:
            if self.mind is not None:
                self.mind.promise(npc, who, True, kind + ":" + word, gt, gt + u["due_h"] * 3600)
            rep.update(key="chat.promise.yes", vars={"thing": word, "when": int(u["due_h"])})
        return rep
