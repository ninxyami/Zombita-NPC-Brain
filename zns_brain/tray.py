"""The small window for players (plan section 9.1): the engine runs in the background, the window says what it does.

    NPC Brain 1.0.0
    Thinking for 12 survivors          (or: Waiting for the game)
    Claude: off
    [x] Start with Windows      [Open folder]  [Stop]

Plain tkinter (it ships inside Python and inside the one-file build). Closing the window stops the engine. If the
game folder isn't found it asks for it once.
"""

import logging
import os
import threading

from . import protocol, shipping
from .engine import Engine, looks_like_game_dir

log = logging.getLogger("zns_brain.tray")
RESTART_S = 10      # the engine stopped on an error: started again after this
RESTARTS = 5        # ...at most this many times a session (then the window says so and waits for you)


def status_words(st, update=None):
    if st.get("state") == "starting":
        line = "Starting..."
    elif st.get("state") == "failed":
        line = "Stopped: see zns_brain.log"
    elif st.get("state") == "thinking":
        n = st.get("npcs", 0)
        line = "Thinking for %d survivor%s" % (n, "" if n == 1 else "s")
    else:
        line = "Waiting for the game"
    extra = "Claude: " + st.get("claude", "off")
    if update:
        extra += "    A new version is out: %s" % update["version"]
    return line, extra


def work(engine, restart_s=RESTART_S, restarts=RESTARTS):
    """The engine in the background. An error that gets out is logged with its traceback (the windowed exe has no
    console: before 11-26 it was lost and the window said "Waiting for the game" for ever), the window says
    "Stopped", and the engine starts again after restart_s, at most `restarts` times."""
    for n in range(restarts + 1):
        try:
            if engine.open() is not None:
                return
            engine.failed = None
            engine.run()
            if engine.stop.is_set() or engine.args.once:
                return
        except Exception:
            log.exception("the NPC Brain engine stopped on an error%s",
                          " (starting again in %d s)" % restart_s if n < restarts else "")
            engine.failed = "error"
            try:
                engine.close()
            except Exception:
                log.exception("closing after the error failed too")
        if n >= restarts or engine.stop.wait(restart_s):
            return


def run(args):
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.title("ZNS NPC Brain")
    root.resizable(False, False)
    if not looks_like_game_dir(args.dir):
        picked = filedialog.askdirectory(title="Where is your Zomboid\\Lua folder?", initialdir=os.path.expanduser("~"))
        if picked:
            args.dir = picked
    engine = Engine(args)
    checker = shipping.UpdateCheck()
    worker = threading.Thread(target=work, args=(engine,), name="zns-engine", daemon=True)
    worker.start()

    tk.Label(root, text="NPC Brain " + protocol.ENGINE_VERSION, font=("Segoe UI", 12, "bold")).pack(padx=16, pady=(12, 2))
    state = tk.Label(root, text="Starting...", font=("Segoe UI", 10))
    state.pack(padx=16)
    extra = tk.Label(root, text="", font=("Segoe UI", 9), fg="#555")
    extra.pack(padx=16, pady=(0, 8))
    row = tk.Frame(root)
    row.pack(padx=12, pady=(0, 12))
    autostart = tk.BooleanVar(value=shipping.starts_with_windows())

    def toggle():
        if not shipping.set_start_with_windows(args.dir, autostart.get()):
            autostart.set(False)

    if shipping.startup_folder() is not None:
        tk.Checkbutton(row, text="Start with Windows", variable=autostart, command=toggle).pack(side="left", padx=4)
    tk.Button(row, text="Open folder", command=lambda: os.startfile(args.dir) if hasattr(os, "startfile")
              else None).pack(side="left", padx=4)

    def stop():
        engine.stop.set()
        root.after(300, root.destroy)

    tk.Button(row, text="Stop", command=stop).pack(side="left", padx=4)
    root.protocol("WM_DELETE_WINDOW", stop)

    def refresh():
        line, more = status_words(engine.status(), checker.check())
        state.config(text=line)
        extra.config(text=more)
        root.after(2000, refresh)

    refresh()
    root.mainloop()
    engine.stop.set()
    worker.join(timeout=5)
    return 0
