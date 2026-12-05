"""`python -m zns_brain --selftest`: prove the whole brain works on this machine without the game.

A pretend Lua side writes zns_out.txt in a temp folder (heartbeats, a snapshot, events, a free-talk line) and
reads what the brain answers. Checks: the bridge handshake, a planner intent, memory in the database, a relationship
nudge from a grudge, a remembered fact, a chat reply (from a stand-in provider, or with --live one real call to the
configured provider: this one costs a little), forgetting. Prints PASS/FAIL per check; exit code 0 = all passed.
"""

import os
import shutil
import tempfile

from . import llm, protocol
from .brain import Brain
from .bridge import JsonlTailer, JsonlWriter, PythonBridge
from .chat import ChatService
from .memory import MemoryStore


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class EchoProvider(llm.Provider):
    """Stand-in for the model: answers from the prompt, so the selftest checks the plumbing, not the AI."""
    name = "echo"

    def available(self):
        return True

    def complete(self, system, messages, timeout):
        said = messages[-1]["content"]
        note = "Tester has a dog named Rex" if "dog" in said.lower() else ""
        return {"say": "A dog? Keep it quiet out there.", "tone": "warm", "remember": note}


class InlineExecutor:
    """Runs a job at once (no threads): deterministic for tests and the selftest."""

    def submit(self, fn, *a, **kw):
        import concurrent.futures
        f = concurrent.futures.Future()
        try:
            f.set_result(fn(*a, **kw))
        except BaseException as e:  # noqa: BLE001
            f.set_exception(e)
        return f

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def fake_rec(npc="ZNS_1", **over):
    r = {"v": 1, "id": npc, "kind": "survivor", "name": "Mara Hill", "alive": True, "x": 100, "y": 200, "z": 0,
         "home": {"x": 100, "y": 200, "z": 0}, "born": 0,
         "needs": {k: 80 for k in ("hunger", "thirst", "energy", "safety", "social", "comfort", "fun", "hygiene")},
         "traits": {"bravery": 30, "kindness": 75, "greed": 40, "sociability": 70, "tidiness": 50, "curiosity": 60,
                    "patience": 50},
         "moodScore": 60, "supplies": {"food": 2, "water": 2}, "rel": {}}
    r.update(over)
    return r


class LuaSim:
    """The Lua end, in Python: writes zns_out.txt, reads zns_in.txt."""

    def __init__(self, folder):
        self.w = JsonlWriter(os.path.join(folder, protocol.OUT_FILE), "lua", boot="lua-selftest")
        self.r = JsonlTailer(os.path.join(folder, protocol.IN_FILE))
        self.gt = 3600 * 100
        self.got = []

    def send(self, msg):
        msg = dict(msg)
        msg.setdefault("gt", self.gt)
        self.w.write(msg)

    def hb(self):
        self.send({"type": "hb", "rt": 0, "ack": self.r.last_n, "ackBoot": self.r.boot, "npcs": 1})

    def read(self):
        new = self.r.poll()
        self.got.extend(new)
        return new

    def of(self, t):
        return [m for m in self.got if m.get("type") == t]


def run(live=False, provider=None, out=print):
    folder = tempfile.mkdtemp(prefix="zns_selftest_")
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        out(("PASS " if ok else "FAIL ") + name + ((" (" + detail + ")") if detail else ""))

    mem = None
    try:
        clock = FakeClock()
        lua = LuaSim(folder)
        bridge = PythonBridge(folder, clock=clock, boot="python-selftest")
        mem = MemoryStore(os.path.join(folder, "zns_memory.db"))
        prov = provider if (live and provider is not None) else EchoProvider()
        chat = ChatService(prov, mem, clock=clock, executor=None if live else InlineExecutor(),
                           budget_s=20.0 if live else 8.0)
        brain = Brain(bridge, seed=1, memory=mem, chat=chat)
        lua.hb()
        lua.send({"type": "snap", "rec": fake_rec(), "ctx": {"hour": 14, "atHome": True, "danger": 0, "jitter": 0},
                  "ask": 1})
        sent = brain.step()
        lua.read()
        check("the game may write the bridge files (ini, cfg, txt, log, json only)",
              all(f.rsplit(".", 1)[-1] in protocol.GAME_WRITABLE for f in (protocol.OUT_FILE, protocol.IN_FILE)),
              protocol.OUT_FILE + ", " + protocol.IN_FILE)
        check("bridge handshake (Python heartbeat seen)", bool(lua.of("hb")))
        check("chat switched on in the heartbeat", lua.of("hb")[-1].get("chat") is True)
        check("planner sent an intent", bool(sent) and bool(lua.of("intent")),
              sent[0]["name"] if sent else "none")
        check("snapshot stored", mem.npc("ZNS_1") is not None)
        # someone hurts her twice: a grudge forms (extra trust drop + a memory line for Lua's ring)
        lua.gt += 60
        lua.send({"type": "event", "npc": "ZNS_1", "kind": "deed", "who": "Tester", "text": "shoved"})
        lua.gt += 60
        lua.send({"type": "event", "npc": "ZNS_1", "kind": "deed", "who": "Tester", "text": "hit"})
        brain.step()
        lua.read()
        rels = [m for m in lua.of("rel") if m["who"] == "Tester"]
        check("grudge: relationship nudges sent", any(m["field"] == "trust" and m["delta"] < 0 for m in rels),
              ", ".join("%s %+g" % (m["field"], m["delta"]) for m in rels))
        check("events in long memory", len(mem.events("ZNS_1")) >= 2)
        # free talk
        lua.gt += 60
        lua.send({"type": "chat", "npc": "ZNS_1", "who": "Tester", "id": 1, "text": "I have a dog, he is called Rex.",
                  "named": False})
        reply = None
        for _ in range(100 if live else 2):
            brain.step()
            lua.read()
            reps = lua.of("reply")
            if reps:
                reply = reps[-1]
                break
            if live:
                import time
                time.sleep(0.25)
                clock.t += 0.25
        check("chat reply came back", reply is not None, reply and reply["text"])
        if reply is not None:
            check("reply is short and clean", len(reply["text"]) <= 180 and "\n" not in reply["text"])
        check("chat stored in long memory", len(mem.recent_chat("ZNS_1", "Tester")) >= 1)
        if not live:
            check("note remembered from the talk", bool(mem.notes("ZNS_1", "Tester")))
            check("remembered note sent to Lua's ring", any(m.get("kind") == "heard" for m in lua.of("fact")))
        # forgetting: a trivial memory 30 game days old goes, a big one stays
        mem.add_event("ZNS_1", lua.gt - 30 * 24 * 3600, "loot", None, "old loot")
        mem.add_event("ZNS_1", lua.gt - 30 * 24 * 3600, "saved", "Tester", "saved me")
        gone = mem.forget(lua.gt)
        kinds = {r["kind"] for r in mem.events("ZNS_1", limit=1000)}
        check("forgetting: faded memory gone, big one kept", gone >= 1 and "loot" not in kinds and "saved" in kinds)
        check("every line Python wrote is valid", all(protocol.check_from_python(m)[0] for m in lua.got
                                                       if m.get("type") != "head"))
    finally:
        if mem is not None:
            mem.close()
        shutil.rmtree(folder, ignore_errors=True)
    out("selftest: %d/%d passed" % (sum(results), len(results)))
    return all(results)
