"""Brain layer 7: big life choices, every few game hours per NPC. Python only DECIDES; Lua's executor does it.

Every choice goes out through the existing contract (docs/PYTHON_BRIDGE_2026-10-22.md): an intent from the shared
list, plus `fact` lines for the memory ring and `rel` lines. Nothing here moves a body. The GO_TOs carry no pace:
Lua's ZNS.Pulse.gaitFor picks walk / run / sneak the way players do in that situation.

| choice      | when                                                          | intent sent                         |
|-------------|---------------------------------------------------------------|-------------------------------------|
| move_out    | home keeps getting dangerous (hurt / hunted / bitten near it) | CLAIM_HOME at a free house far away |
| leave_area  | home unsafe and no free house in reach                        | GO_TO 60-90 tiles away from trouble |
| pair_up     | two survivors who like and trust each other, both unpaired    | GO_TO the partner (their home)      |
| join_group  | lonely, likes someone who already lives with others           | GO_TO that household                |
| join_player | trusts and likes a player a lot, lonely or unsafe             | VISIT the player (Lua's companion   |
|             |                                                               | offer takes it from there)          |
| wish_player | the same, but this server has companions off (release stage   | nothing: one honest memory fact     |
|             | < 3, ctx.allows.companions == false), or that player can't    | ("I'd go with X if I could leave",  |
|             | take one more now (ctx.compFull: their limit or safehouse's)  | "...but X has enough people along") |

Companions off (companion honesty 12-04): Lua sends ctx.allows = {companions: false} while the release stage has no
companions (shared/ZNS/ZNS_ReleaseData.lua). Then join_player is never chosen: no "I want to ask X if I can come
along" in the diary and no VISIT for an offer Lua will never make. A missing flag (an older mod) means allowed, the
old behaviour; an older engine ignores the flag (Lua refuses the offer and the ask on its own).

CLAIM_HOME while it still has a home is a move: Lua accepts it from Python only for a building at least
MOVE_MIN_D tiles from the current home (ZNS_Bridge B.feasible), else rejects it with "has a home".
"""

import math

from . import memory as M

EVERY_H = 3                 # a life choice is considered at most this often per NPC (game hours)
COOLDOWN_H = {"move_out": 48, "leave_area": 48, "pair_up": 1e9, "join_group": 72, "join_player": 24,
              "wish_player": 72}
DANGER_KINDS = {"hurt": 1.0, "hunted": 0.6, "saw_zombies": 0.3, "bitten": 2.0, "downed": 2.0, "dying": 2.0,
                "fought": 0.5}
HOME_R = 25                 # tiles: trouble this close to home counts against home
MOVE_MIN_D = 30             # same as ZNS_Bridge B.MOVE_MIN_D
LEAVE_D = (60, 90)
PAIR_LIKING, PAIR_TRUST = 40, 30
PLAYER_TRUST, PLAYER_LIKING, PLAYER_FEAR_MAX = 45, 40, 20
GROUP_LIKING = 25
TTL = {"move_out": 1800, "leave_area": 1800, "pair_up": 1200, "join_group": 1200, "join_player": 1800,
       "wish_player": 0}


def allows(ctx, system):
    """May `system` run on this server? Lua's ctx.allows says only what is OFF; a missing key or no ctx.allows at
    all (an older mod) = allowed, the old behaviour."""
    a = (ctx or {}).get("allows")
    return not (isinstance(a, dict) and a.get(system) is False)


def d2(ax, ay, bx, by):
    return (ax - bx) ** 2 + (ay - by) ** 2


def home_danger(mem, npc, rec, gt):
    """Weighted trouble near home in the last game day, and the centre of it (or None)."""
    home = rec.get("home")
    if not home:
        return 0.0, None
    score, sx, sy, n = 0.0, 0.0, 0.0, 0
    for r in mem.events(npc, since_gt=gt - 24 * 3600, kinds=tuple(DANGER_KINDS), limit=200):
        if r["x"] is None or d2(r["x"], r["y"], home["x"], home["y"]) > HOME_R * HOME_R:
            continue
        score += DANGER_KINDS[r["kind"]]
        sx, sy, n = sx + r["x"], sy + r["y"], n + 1
    return score, ((sx / n, sy / n) if n else None)


def away_spot(rec, centre, rand, dist=None):
    """A spot LEAVE_D tiles from home (or where it stands), away from `centre` when known."""
    home = rec.get("home") or {"x": rec["x"], "y": rec["y"], "z": rec.get("z", 0)}
    if centre is not None and d2(centre[0], centre[1], home["x"], home["y"]) > 1:
        ang = math.atan2(home["y"] - centre[1], home["x"] - centre[0])
    else:
        ang = rand(360) * math.pi / 180.0
    if dist is None:
        dist = LEAVE_D[0] + rand(LEAVE_D[1] - LEAVE_D[0] + 1)
    return {"x": math.floor(home["x"] + math.cos(ang) * dist), "y": math.floor(home["y"] + math.sin(ang) * dist),
            "z": 0}


def threshold(rec):
    """Braver NPCs put up with more before they give up a home."""
    return 2.0 + (rec.get("traits", {}).get("bravery", 50) or 50) / 40.0


def choose(mem, npc, rec, ctx, gt, snaps, rand):
    """The life choice for this NPC now, or None. snaps = {npc: (rec, ctx, gt)} of every NPC Python knows.
    Returns {"choice", "name", "p", "facts": [(npc, kind, text, who)], "rels": [(npc, who, field, delta)], "detail"}."""
    if rec.get("alive") is False or (ctx.get("danger") or 0) >= 0.3:
        return None
    last = mem.last_life(npc, "considered")
    if last is not None and gt - last < EVERY_H * 3600:
        return None
    mem.log_life(npc, "considered", gt)

    def ready(choice):
        t = mem.last_life(npc, choice)
        return t is None or gt - t >= COOLDOWN_H[choice] * 3600

    name = rec.get("name") or npc
    # 1. home is no longer safe: move out (a free house far enough away) or leave the area
    score, centre = home_danger(mem, npc, rec, gt)
    if rec.get("home") and score >= threshold(rec):
        free = ctx.get("freeHouse")
        home = rec["home"]
        if free and ready("move_out") and d2(free["x"], free["y"], home["x"], home["y"]) >= MOVE_MIN_D * MOVE_MIN_D:
            p = {"x": free["x"], "y": free["y"], "z": free.get("z", 0)}
            return pick("move_out", "CLAIM_HOME", p, [(npc, "life", "My home got too dangerous. I'm moving out", None)],
                        [], "danger %.1f" % score)
        if ready("leave_area") and ready("move_out"):
            return pick("leave_area", "GO_TO", away_spot(rec, centre, rand),
                        [(npc, "life", "Too many close calls around here. I'm leaving this area", None)], [],
                        "danger %.1f" % score)
    if rec.get("kind") != "survivor":
        return None
    rel = rec.get("rel") or {}
    social = (rec.get("needs") or {}).get("social", 70)
    partner = mem.partner(npc)
    # 2. pair up with another survivor both like and trust
    if partner is None and ready("pair_up"):
        best = None
        for other, r in sorted(rel.items()):
            o = snaps.get(other)
            if o is None or other == npc or mem.partner(other) is not None:
                continue
            orec = o[0]
            if orec.get("alive") is False or orec.get("kind") != "survivor":
                continue
            back = (orec.get("rel") or {}).get(npc) or {}
            if (r.get("liking") or 0) >= PAIR_LIKING and (r.get("trust") or 0) >= PAIR_TRUST \
                    and (back.get("liking") or 0) >= PAIR_LIKING and (back.get("trust") or 0) >= PAIR_TRUST:
                both = (r.get("liking") or 0) + (back.get("liking") or 0)
                if best is None or both > best[0]:
                    best = (both, other, orec)
        if best is not None:
            _, other, orec = best
            mem.pair(npc, other, gt)
            mem.log_life(other, "pair_up", gt, npc)
            oname = orec.get("name") or other
            target = orec.get("home") if (orec.get("home") and not rec.get("home")) else None
            if target is None:
                target = {"x": orec["x"], "y": orec["y"], "z": orec.get("z", 0)}
            p = {"x": target["x"], "y": target["y"], "z": target.get("z", 0)}
            facts = [(npc, "life", "%s and I are together now" % oname, other),
                     (other, "life", "%s and I are together now" % name, npc)]
            rels = [(npc, other, "familiarity", 5), (other, npc, "familiarity", 5),
                    (npc, other, "trust", 5), (other, npc, "trust", 5)]
            return pick("pair_up", "GO_TO", p, facts, rels, other)
    # 3. join a player it trusts a lot, when lonely or unsafe. Companions off on this server: no plan to ask (Lua
    #    would refuse it), at most an honest wish for the diary, rarely (wish_player: facts only, no intent)
    comp_ok = allows(ctx, "companions")
    # stage 3 (12-05): players who can't take a companion now (their limit, or their safehouse's). Lua would make no
    # offer to them, so asking is no plan: an honest wish instead ("X has enough people along")
    full = set(w for w in ((ctx or {}).get("compFull") or []) if isinstance(w, str))
    if ready("join_player" if comp_ok else "wish_player") and (social < 45 or score >= threshold(rec) / 2):
        best = None
        for who, r in sorted(rel.items()):
            if who in snaps or not M.is_person(who):
                continue
            if (r.get("trust") or 0) >= PLAYER_TRUST and (r.get("liking") or 0) >= PLAYER_LIKING \
                    and (r.get("fear") or 0) < PLAYER_FEAR_MAX:
                seen = mem.person(npc, who)["last_gt"]
                if seen is None or gt - seen > 48 * 3600:
                    continue
                key = (r.get("trust") or 0) + (r.get("liking") or 0)
                if best is None or key > best[0]:
                    best = (key, who)
        if best is not None and not comp_ok:
            who = best[1]
            return pick("wish_player", None, None,
                        [(npc, "life", "I'd go with %s if I could leave this place" % who, who)], [], who)
        if best is not None and best[1] in full:
            who = best[1]
            if ready("wish_player"):
                return pick("wish_player", None, None,
                            [(npc, "life", "I'd go with %s, but they have enough people with them" % who, who)],
                            [], who)
            best = None
        if best is not None:
            who = best[1]
            return pick("join_player", "VISIT", {"who": who},
                        [(npc, "life", "I want to ask %s if I can come along" % who, who)], [], who)
    # 4. join a household of people it likes
    if partner is None and ready("join_group") and social < 35 \
            and (rec.get("traits") or {}).get("sociability", 50) >= 50:
        homes = {}
        for other, o in snaps.items():
            orec = o[0]
            h = orec.get("home")
            if other == npc or not h or orec.get("alive") is False:
                continue
            homes.setdefault((round(h["x"] / 3), round(h["y"] / 3)), []).append((other, orec))
        best = None
        for _, members in sorted(homes.items()):
            if len(members) < 2:
                continue
            like = max((rel.get(o) or {}).get("liking") or 0 for o, _ in members)
            if like >= GROUP_LIKING and (best is None or like > best[0]):
                best = (like, members)
        if best is not None:
            members = best[1]
            h = members[0][1]["home"]
            names = " and ".join(sorted((m[1].get("name") or m[0]) for m in members[:2]))
            return pick("join_group", "GO_TO", {"x": h["x"], "y": h["y"], "z": h.get("z", 0)},
                        [(npc, "life", "I'm going to see if %s will take me in" % names, members[0][0])], [],
                        ",".join(sorted(m[0] for m in members)))
    return None


def pick(choice, name, p, facts, rels, detail):
    """name None = a choice with no intent (wish_player): only its facts and rels go out."""
    return {"choice": choice, "name": name, "p": p, "facts": facts, "rels": rels, "detail": detail,
            "ttl": TTL[choice]}
