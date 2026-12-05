"""Getting the engine started with the machine, and knowing when it's out of date (plan section 9).

Nothing here installs anything by itself: the Windows task and the systemd file are printed for the player or admin
to run, and "start with Windows" is the player's own tick box in the tray window (a small .cmd in their Startup
folder, no admin rights). The update check is off until RELEASES_URL (or the `update_url` setting) names a
releases feed; then it asks at most once a day and only says so, it never downloads.
"""

import json
import logging
import os
import shlex
import sys
import time
import urllib.request

from . import protocol

log = logging.getLogger("zns_brain.shipping")

RELEASES_URL = ""           # e.g. a GitHub "releases/latest" API address; set when the download host is decided
STARTUP_NAME = "ZNS NPC Brain.cmd"


def command(dir_):
    """How to start this engine again: the frozen exe itself, or this Python with -m zns_brain."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--dir", dir_]
    return [sys.executable, "-m", "zns_brain", "--dir", dir_]


def windows_task(dir_):
    """A Task Scheduler line: start at log on, restart on failure (the player or admin runs it once)."""
    cmd = " ".join('"%s"' % c if " " in c else c for c in command(dir_))
    return ("Run once in a normal Command Prompt (not as admin), then the engine starts each time you log on:\n\n"
            'schtasks /Create /TN "ZNS NPC Brain" /SC ONLOGON /RL LIMITED /F /TR "%s"\n\n'
            'Remove it again: schtasks /Delete /TN "ZNS NPC Brain" /F' % cmd.replace('"', '\\"'))


def systemd_unit(dir_, user=None, after="zomboid.service"):
    """A service file for a Linux server: starts after (and stops with) the PZ server's own service, restarts itself."""
    user = user or os.environ.get("USER") or "zomboid"
    exe = " ".join(shlex.quote(c) for c in command(dir_))
    return """# /etc/systemd/system/zns-npc-brain.service  (check User, the paths and After= first)
[Unit]
Description=Zombita NPC System: NPC Brain engine
After={after}
PartOf={after}

[Service]
User={user}
WorkingDirectory={wd}
ExecStart={exe}
Restart=always
RestartSec=5
Nice=10
MemoryMax=512M
# only for the Claude modes: a file only this user can read, with the line ANTHROPIC_API_KEY=...
EnvironmentFile=-/etc/zns-npc-brain.env

[Install]
WantedBy=multi-user.target

# then: sudo systemctl daemon-reload && sudo systemctl enable --now zns-npc-brain
""".format(after=after, user=user, exe=exe,
           wd=shlex.quote(os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
                          else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def startup_folder():
    """The current user's Windows Startup folder, or None (not Windows)."""
    appdata = os.environ.get("APPDATA")
    if os.name != "nt" or not appdata:
        return None
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def set_start_with_windows(dir_, on):
    """The tray window's tick box: a small .cmd in the user's own Startup folder (or removed). Returns True if done."""
    folder = startup_folder()
    if folder is None:
        return False
    path = os.path.join(folder, STARTUP_NAME)
    if not on:
        if os.path.exists(path):
            os.remove(path)
        return True
    cmd = command(dir_) + ["--tray"]
    line = 'start "" ' + " ".join('"%s"' % c for c in cmd)
    with open(path, "w", encoding="ascii", errors="replace", newline="\r\n") as f:
        f.write("@echo off\n" + line + "\n")
    return True


def starts_with_windows():
    folder = startup_folder()
    return folder is not None and os.path.exists(os.path.join(folder, STARTUP_NAME))


def newer(a, b):
    """version a newer than b ("1.10.0" > "1.9.2")."""
    def parts(v):
        return [int(x) for x in str(v).replace("v", "").split(".") if x.isdigit()]
    return parts(a) > parts(b)


class UpdateCheck:
    """At most once a day (and never without a feed address): is there a newer engine? Says so, never downloads."""

    def __init__(self, url=None, clock=time.time, fetch=None):
        self.url = url if url is not None else RELEASES_URL
        self.clock = clock
        self.fetch = fetch or self._fetch
        self.last = None
        self.found = None

    def _fetch(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "zns-npc-brain/" + protocol.ENGINE_VERSION,
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def check(self):
        """{"version", "page"} when a newer engine is out, else None."""
        if not self.url:
            return None
        now = self.clock()
        if self.last is not None and now - self.last < 86400:
            return self.found
        self.last = now
        try:
            data = self.fetch(self.url)
        except Exception as e:          # offline, blocked, a bad answer: just try again tomorrow
            log.info("update check skipped: %s", e)
            return self.found
        v = (data or {}).get("tag_name") or (data or {}).get("version")
        if v and newer(v, protocol.ENGINE_VERSION):
            self.found = {"version": str(v).lstrip("v"), "page": (data or {}).get("html_url") or self.url}
            log.info("a newer NPC Brain engine is out: %s (%s)", self.found["version"], self.found["page"])
        return self.found
