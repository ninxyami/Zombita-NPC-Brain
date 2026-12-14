"""Run the NPC Brain engine next to the game. Guide: docs/PYTHON_BRAIN_RUN_GUIDE_2026-10-22.md.

    python -m zns_brain                              (single player: watches ~/Zomboid/Lua)
    python -m zns_brain --dir "C:/Users/<server account>/Zomboid/Lua"          (a server)
    python -m zns_brain --tray                       (the small window: status, start with Windows)
    python -m zns_brain --selftest                   (no game needed)
    python -m zns_brain --print-task / --print-systemd   (how to start it with the machine: printed, never installed)
    python -m zns_brain --serve 8765 --dir DIR       (a remote engine: a relay next to the game mirrors the files)

The engine thinks with no key and no internet. The two Claude modes are OFF unless switched on in zns_brain.cfg (in
--dir, see settings.py) or with --ai-diary on / --ai-live on, plus ANTHROPIC_API_KEY in the environment (never in a
file) and `pip install anthropic`. With both off the anthropic library is never imported.
"""

import argparse
import logging
import logging.handlers
import os
import sys

from . import llm, shipping
from . import settings as S
from .chat import BUDGET_S, MAX_CALLS_PER_HOUR
from .engine import Engine, default_dir


def setup_logging(path, verbose):
    handlers = [logging.StreamHandler(sys.stdout)] if sys.stdout is not None else []
    if path:
        handlers.append(logging.handlers.RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3,
                                                             encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log_uncaught()


def log_uncaught():
    """Errors nothing caught go to the log with their traceback (the windowed exe has no console, sweep 11-20 #16)."""
    import threading

    def hook(kind, value, tb):
        if issubclass(kind, KeyboardInterrupt):
            return sys.__excepthook__(kind, value, tb)
        logging.getLogger("zns_brain").critical("uncaught error", exc_info=(kind, value, tb))

    sys.excepthook = hook
    def thread_hook(a):
        if a.exc_type is not SystemExit:
            hook(a.exc_type, a.exc_value, a.exc_traceback)

    threading.excepthook = thread_hook


def parser():
    ap = argparse.ArgumentParser(prog="zns_brain", description="Zombita NPC System: the NPC Brain engine")
    ap.add_argument("--dir", default=default_dir(), help="the game's Lua folder (zns_out.txt / zns_in.txt; on game "
                    "builds from the 12-14 patch on they are in its mod_storage/zombitanpcsystem twin, found by "
                    "itself)")
    ap.add_argument("--db", default=None, help="long memory database (default: zns_memory.db in --dir)")
    ap.add_argument("--log", default=None, help="log file (default: zns_brain.log in --dir); '-' = screen only")
    ap.add_argument("--config", default=None, help="settings file (default: zns_brain.cfg in --dir)")
    ap.add_argument("--ai-diary", choices=("on", "off"), default=None,
                    help="the living diary (nightly Haiku, weekly Sonnet, batched); default from the settings: off")
    ap.add_argument("--ai-live", choices=("on", "off"), default=None,
                    help="live Claude (Haiku close calls and typed talk, Sonnet big choices); default: off")
    ap.add_argument("--provider", default=None, help="old switch: 'anthropic' = --ai-live on, 'off' = --ai-live off")
    ap.add_argument("--model", default=None, help="live talk model (default: live_model in the settings)")
    ap.add_argument("--budget", type=float, default=BUDGET_S, help="real seconds a typed line waits for the model")
    ap.add_argument("--max-calls", type=int, default=MAX_CALLS_PER_HOUR, help="talk model calls per real hour")
    ap.add_argument("--guard-words", default=None, help="extra blocked words/phrases, one per line")
    ap.add_argument("--no-life", action="store_true", help="no life choices")
    ap.add_argument("--planner-only", action="store_true", help="the old daily-plan port only")
    ap.add_argument("--interval", type=float, default=0.5, help="real seconds between polls while the game runs")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--once", action="store_true", help="one poll, then exit")
    ap.add_argument("--tray", action="store_true", help="the small status window (start with Windows from there)")
    ap.add_argument("--serve", type=int, default=None, metavar="PORT",
                    help="also serve the bridge files over HTTP for a relay (token in ZNS_RELAY_TOKEN)")
    ap.add_argument("--print-task", action="store_true", help="print the Windows Task Scheduler command, then exit")
    ap.add_argument("--print-systemd", action="store_true", help="print a systemd service file, then exit")
    ap.add_argument("--version", action="store_true", help="print the engine version, then exit")
    ap.add_argument("--selftest", action="store_true", help="check the brain without the game, then exit")
    ap.add_argument("--live", action="store_true", help="with --selftest: one real call to Claude")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def main(argv=None):
    args = parser().parse_args(argv)
    if args.version:
        from . import protocol
        print("NPC Brain engine %s (bridge protocols %s, mod %s or newer)" %
              (protocol.ENGINE_VERSION, protocol.PROTOS, protocol.MIN_MOD))
        return 0
    if args.print_task:
        print(shipping.windows_task(args.dir))
        return 0
    if args.print_systemd:
        print(shipping.systemd_unit(args.dir))
        return 0
    if args.selftest:
        setup_logging(None, args.verbose)
        logging.getLogger().setLevel(logging.WARNING if not args.verbose else logging.DEBUG)
        prov = llm.make("anthropic", args.model or S.DEFAULTS["live_model"]) if args.live else None
        if args.live and not prov.available():
            print("FAIL --live: Claude not available (pip install anthropic, set ANTHROPIC_API_KEY)")
            return 1
        from . import selftest
        return 0 if selftest.run(live=args.live, provider=prov) else 1
    os.makedirs(args.dir, exist_ok=True)
    setup_logging(None if args.log == "-" else (args.log or os.path.join(args.dir, "zns_brain.log")), args.verbose)
    if args.tray:
        from . import tray
        return tray.run(args)
    log = logging.getLogger("zns_brain")
    engine = Engine(args)
    server = None
    if args.serve is not None:
        from . import relay
        server = relay.serve(args.dir, args.serve, os.environ.get("ZNS_RELAY_TOKEN"))
        if server is None:
            return 1
    try:
        code = engine.open()
        if code is not None:
            return code
        return engine.run()
    except KeyboardInterrupt:
        log.info("stopped by hand")
        return 0
    finally:
        engine.close()
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    sys.exit(main())
