"""Zombita NPC System: the optional Python "big brain" (Nin's server only).

Mirrors the Lua brain's shared pieces (ZNS_Intents.lua, ZNS_Schema.lua, ZNS_Planner.lua) and talks to the game over
the file bridge in docs/PYTHON_BRIDGE_2026-10-22.md. Layers 5-7 on top: long memory (memory.py, SQLite),
relationships (relations.py), life choices (life.py) and free talk (chat.py + llm.py + guard.py). Stdlib only;
free talk needs the optional `anthropic` package and a key in the environment.
"""

from . import intents, schema, planner, protocol, bridge, memory, relations, life, guard, llm, chat, brain  # noqa: F401
