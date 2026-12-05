"""One NPC Brain engine per game folder: a lock file next to the bridge files.

The lock is an OS file lock on `zns_engine.lock` (msvcrt on Windows, fcntl elsewhere), so it goes away by itself
when the process dies: a crash never leaves a stale lock behind. A second engine pointed at the same folder (a double
click, a restart loop overlapping a slow shutdown) gets False and waits instead of thinking too.
"""

import os

LOCK_FILE = "zns_engine.lock"

try:
    import msvcrt
except ImportError:          # not Windows
    msvcrt = None
try:
    import fcntl
except ImportError:          # Windows
    fcntl = None


class EngineLock:
    def __init__(self, folder):
        self.path = os.path.join(folder, LOCK_FILE)
        self.f = None

    def acquire(self):
        """True if we hold the lock now (and keep it until release or exit)."""
        if self.f is not None:
            return True
        f = open(self.path, "a+")
        try:
            if msvcrt is not None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()) + "\n")
        f.flush()
        self.f = f
        return True

    def release(self):
        if self.f is None:
            return
        try:
            if msvcrt is not None:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.f.close()
        self.f = None
