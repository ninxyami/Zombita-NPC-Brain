"""The mod build this engine was made from (docs/VERSION_CHECK_2026-11-27.md).

tools/bump_version.py writes this line together with ZNS.BUILD (and ZNS.VERSION, X.Y.Z from 12-12) in
shared/ZNS/ZNS_Config.lua, so an engine exe made from the same folder carries the same build stamp. The engine sends it in every heartbeat (hb.build); the mod tells the
player once when the engine and the mod are far apart. Do not edit by hand: run tools/bump_version.py.
"""

MOD_BUILD = "2026.12.12.5"
