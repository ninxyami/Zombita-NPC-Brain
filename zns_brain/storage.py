"""Where the game keeps the mod's bridge files, on both game builds (the 12-14 game patch).

Older builds (SoUP's 26486687 and before): the mod's getFileWriter / getFileReader use Zomboid/Lua/<name>.
The 12-14 public build (27379912) sends both through zombie.Lua.ModStorage: EVERY write goes to
Zomboid/mod_storage/zombitanpcsystem/<name> (ZomboidFileSystem.getModStorageDir(<mod id> lower case)); a read takes
that file when it exists, else Zomboid/Lua/<name>. The mod's side of this: shared/ZNS/ZNS_Disk.lua.

So on the new build Lua writes zns_out.txt into mod_storage, and reads zns_in.txt from mod_storage when one is there,
else from Lua/. The rule here: of the pair (Zomboid/Lua, Zomboid/mod_storage/zombitanpcsystem), the bridge files live
in the folder whose zns_out.txt the game wrote last (newest change time); with neither there yet, the folder the
engine was given (--dir). The bridge looks again every FOLLOW_S and moves when the game moves (a game update between
two restarts), so zns_in.txt always goes where Lua reads it first.

Everything else of the engine (its lock, zns_brain.cfg, zns_brain.log, the memory and spend databases, the Zombita
social feed) stays in --dir: Python writes those itself, the game patch doesn't touch them.
"""

import os

from . import protocol

MOD_ID = "zombitanpcsystem"      # mod.info id ZombitaNPCSystem, lower case (ModStorage.forMod)
STORAGE = "mod_storage"          # ZomboidFileSystem.getModStorageDir: <Zomboid>/mod_storage/<id>
LUA = "Lua"                      # LuaManager.getLuaCacheDir: <Zomboid>/Lua (the old place, still read)
FOLLOW_S = 5                     # real seconds between two looks at which folder the game writes
SWITCH_S = 2.0                   # the other folder's zns_out.txt must be this much newer to move (no flip-flop)


def is_storage_dir(path):
    """True for a <Zomboid>/mod_storage/zombitanpcsystem folder."""
    a = os.path.abspath(path)
    return os.path.basename(a).lower() == MOD_ID and os.path.basename(os.path.dirname(a)).lower() == STORAGE


def sibling(path):
    """The other folder of the pair: <Zomboid>/Lua <-> <Zomboid>/mod_storage/zombitanpcsystem."""
    a = os.path.abspath(path)
    if is_storage_dir(a):
        return os.path.join(os.path.dirname(os.path.dirname(a)), LUA)
    return os.path.join(os.path.dirname(a), STORAGE, MOD_ID)


def pair(path):
    """(the folder given, its sibling)."""
    return path, sibling(path)


def changed(path):
    """A file's last change (seconds), or None when it isn't there."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def pick(path, current=None, name=protocol.OUT_FILE):
    """The folder of the pair the game writes `name` in now: the newest copy wins; `current` keeps its place unless
    the other copy is SWITCH_S newer; with no copy anywhere, `current` or the folder given."""
    here = current or path
    there = sibling(here) if current else sibling(path)
    t_here, t_there = changed(os.path.join(here, name)), changed(os.path.join(there, name))
    if t_there is None:
        return here
    if t_here is None or t_there > t_here + SWITCH_S:
        return there
    return here


def where(path, current=None):
    """For messages: "Zomboid/Lua" or "Zomboid/mod_storage/zombitanpcsystem" (the folder pick() chose)."""
    return "Zomboid/mod_storage/" + MOD_ID if is_storage_dir(pick(path, current)) else "Zomboid/Lua"
