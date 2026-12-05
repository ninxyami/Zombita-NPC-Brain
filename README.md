# Zombita NPC System: the NPC Brain

The NPC Brain for the [Zombita NPC System](https://steamcommunity.com/sharedfiles/filedetails/?id=3851162363) mod for Project Zomboid (Build 42).

It's a small program that runs next to the game and does the NPCs' thinking: what to do next, who they like, when a
fight isn't worth it, and what they remember about you. The game still runs their reflexes, so the NPCs work without
it. With it, they plan and decide better. Its habits were learned from real players on the SoUP server.

It is optional. It needs no account, no API key and no internet.

> **Please read:** the mod is made for the SoUP server and is in early beta. You can use it in your own game or
> server, but you may not get every feature, and things can change or break between updates.

Current build: **2026.12.05.3**

## Which download do I need?

| Your setup | Download | Where it runs |
|---|---|---|
| Single player, or hosting from your own Windows PC | [Windows version](../../releases/latest/download/ZNS_NPC_Brain_Windows.zip) | Your PC |
| Dedicated server on Windows | [Windows version](../../releases/latest/download/ZNS_NPC_Brain_Windows.zip) | The server machine |
| Dedicated server on Linux or macOS | [Python version](../../releases/latest/download/ZNS_NPC_Brain_Python.zip) | The server machine |
| You already have Python 3.10 or newer | Either one | Where the world runs |

All builds are on the [Releases page](../../releases).

**The one rule: it runs where the world runs.** The game and the Brain talk through small files in the
`Zomboid/Lua` folder of the machine that runs the world. If you play on someone else's server, running the Brain on
your own PC does nothing, even as an admin. The server owner runs it on the server. Players on a server never need it.

## Single player or hosting from your PC (Windows)

1. Unzip the Windows download anywhere, for example your Desktop. Keep the files together: the exe needs the
   `_internal` folder next to it.
2. Double-click **ZNS NPC Brain.exe**. A black window opens. After a few seconds it says **brain up**.
3. Start Project Zomboid and load your save with the mod on. The order doesn't matter.
4. Keep the window open while you play. You can minimize it. Close it with the X when you're done.

**Windows SmartScreen:** the first time, a blue box may say "Windows protected your PC". The program is new and not
signed. Click **More info**, then **Run anyway**. If your antivirus stops it, you can allow it or just play without
the Brain.

## Dedicated server on Windows

1. Copy the Windows folder to the server machine.
2. Start **ZNS NPC Brain.exe** there, as the same Windows account that runs the server.
3. If the server keeps its Zomboid folder somewhere else (it starts with `-cachedir`), point the Brain at that
   folder's Lua folder from a command window:

```
"ZNS NPC Brain.exe" --dir "D:\PZServer\Zomboid\Lua"
```

## Dedicated server on Linux or macOS

1. Check Python: `python3 --version` must say 3.10 or newer. Nothing else to install.
2. Get the code onto the server, either the Python download from the Releases page or:

```
git clone <this repo's address> ~/zns_brain_run
```

3. Run the self-check. Every line should say PASS:

```
cd ~/zns_brain_run && python3 -m zns_brain --selftest
```

4. Start it in a session that stays open after you log out (tmux shown, screen works too):

```
tmux new -s zns_brain
cd ~/zns_brain_run && python3 -m zns_brain --dir ~/Zomboid/Lua
# detach: Ctrl-B then D      come back: tmux attach -t zns_brain
```

To stop it, press Ctrl-C in its window and wait. Don't kill every python process on the box.

## Is it working?

- The Brain's window or log says **brain up**, then shows lines from the game once a save is loaded.
- On a server: within about 10 seconds the server console says the NPC Brain engine thinks now.
- In game, an admin sees **Thinker NPC Brain engine** at the top of the NPC admin panel.
- The sandbox option **Use the NPC Brain engine** is on by default. If you turned it off, turn it back on.

## Updating

Use the Brain from the same update as the mod. When a new mod update comes out, get the new Brain too: stop the old
one, replace its folder (or `git pull`), start it again. What the NPCs remember stays. Staff get a note in game when
the Brain and the mod are far apart.

## If something looks wrong

- **"nothing from the game yet"**: the game or server isn't running yet, or the mod isn't on. It keeps waiting,
  that's fine.
- **"another NPC Brain engine is running"**: it's open twice. Close one.
- The log is **zns_brain.log** in the `Zomboid/Lua` folder. Please attach that file to any bug report.

## Removing it

Close it and delete its folder. It installs nothing. The NPCs' memory is `zns_memory.db` in the `Zomboid/Lua`
folder: delete that too if you want them to start fresh.

## Licence

Free to use in single player and on your own server. Please don't reupload it or pass it off as your own. See
[LICENSE.md](LICENSE.md). Want to build on it? Just ask on the [Workshop page](https://steamcommunity.com/sharedfiles/filedetails/?id=3851162363).
