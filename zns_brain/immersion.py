"""World immersion, the Brain half (lane IMMERSION, 12-12; docs/LANE_IMMERSION_2026-12-12.md).

Lua (server/ZNS/ZNS_Immersion.lua) knows what each NPC could have seen, been told or heard about a player and the
world, from what other mods report through API 1.13 (a card a player holds, a skateboard, a supply drop). Two things
reach the Brain:

- a "noticed" event per new fact (ZNS_Bridge.event): stored like any event, so mem.person_summary and the story lines
  already carry it into every later chat;
- ctx.wi in a chat line: at most MAX_LINES short plain lines ("Nin holds the Mechanic card (saw it); you love
  cars", "world: a supply drop landed by the river (heard it around)"). chat_lines() turns them into prompt lines.

The lines are data from the game: cleaned here (strings only, one line, cut) and never treated as instructions.
"""

MAX_LINES = 5            # = ZNS_ImmersionData.BRAIN_TOP
MAX_LEN = 160            # = the Lua cut


def clean(v):
    """ctx.wi made safe: a list of at most MAX_LINES one-line strings without double quotes, or []."""
    if not isinstance(v, (list, tuple)):
        return []
    out = []
    for s in v:
        if not isinstance(s, str):
            continue
        s = " ".join(s.replace('"', "'").split())[:MAX_LEN]
        if s:
            out.append(s)
        if len(out) >= MAX_LINES:
            break
    return out


def chat_lines(ctx, who):
    """Prompt lines for what this NPC knows of `who` and the world ([] when there is nothing)."""
    facts = clean((ctx or {}).get("wi"))
    if not facts:
        return []
    people = [f for f in facts if not f.startswith("world: ")]
    world = [f[len("world: "):] for f in facts if f.startswith("world: ")]
    lines = []
    if people:
        lines.append("What you know about " + str(who) + " from around here (only bring it up if it fits; you only "
                     "know it the way it says):")
        lines.extend("- " + f for f in people)
    if world:
        lines.append("What's been going on around here that you know of:")
        lines.extend("- " + f for f in world)
    return lines
