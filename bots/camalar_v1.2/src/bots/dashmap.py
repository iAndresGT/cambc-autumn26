"""Dash geometry shared by the draft and the bots (no teleport crystals).

A dash moves up to 2 tiles over walls-free tiles and may cross holes, but must land
on a walkable tile. The only way a dash opens new ground is crossing a ONE-tile
hole: walkable A, hole h, walkable L with A and L on opposite sides of h
(horizontal, vertical or diagonal). Such holes are "bridge holes". Wider holes
(2+ tiles) cannot be crossed; bent crossings are ignored on purpose (conservative:
draft and movement use exactly the same definition, so they never disagree).
"""
import cambc
from cambc import game_map
from bots import roster

_bridges = None


def _shift(board, dx, dy):
    b = board.shift_right(dx) if dx else board
    return b.shift_up(dy) if dy else b


def bridge_holes():
    """Bitboard of crossable holes (cached, static: copy() before mutating)."""
    global _bridges
    if _bridges is None:
        holes = game_map.holes()
        if holes.is_empty():
            _bridges = holes
            return _bridges
        walkable = ~(game_map.walls() | holes | game_map.altars()
                     | game_map.spawn_region(cambc.Team.ENEMY))
        ok = cambc.Bitboard()
        for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
            ok |= _shift(walkable, dx, dy) & _shift(walkable, -dx, -dy)
        _bridges = holes & ok
    return _bridges


def can_dash(name):
    """Travel dash only. A combat dash is a weapon (Heart of Ruin) and is never a crossing."""
    return bool(roster.spec(name).travel_dash)


def squad_can_dash(squad):
    """Island camps are only planned when EVERY squad member can dash (one shared target)."""
    return bool(squad) and all(can_dash(n) for n in squad)


def bridge_step(me, blocked, goals, key=None, hold=None):
    """One walk / dash towards `goals` that are only reachable over bridge holes. True if moved.

    The field is computed with bridge holes passable: the champion walks while the next tile is
    walkable (the dash stays ready) and dashes over the hole when it is not. With the dash on
    cooldown it waits at the edge.
    """
    from bots.common import (distance_field, fresh_field, free_step, dash_blocked, safe_move,
                             touch, log)
    bridges = bridge_holes()
    if bridges.is_empty() or not can_dash(me.champion_name()) or not me.can_move():
        return False
    pos = me.position()
    free = blocked & ~bridges
    bkey = ("br",) + tuple(key) if key else None
    field, reused = distance_field(pos, free, goals, bkey)
    if field.get(pos) >= 65535:
        return False
    step = free_step(field, pos, blocked)
    if step is not None:
        return safe_move(me, step)
    if reused:                                       # stale field: units moved, plan again
        field = fresh_field(pos, free, goals, bkey)
    if not me.can_cast():
        return False
    dash = None
    for ability in me.abilities():
        if ability.is_dash() and ability.is_ready():
            dash = ability
            break
    if dash is None:
        return False                                 # wait for the cooldown at the edge
    if hold is not None and hold():
        return False                                 # waiting for the rest of the strike
    here = field.get(pos)
    best = None
    landings = dash_blocked(pos).reachable_tiles(pos, 2) & ~blocked
    landings.set(pos, False)
    for tile in landings.positions():
        value = field.get(tile)
        if value < here and (best is None or value < best[0]):
            best = (value, tile)
    if best is None:
        return False
    try:
        used = bool(dash.use(best[1]))
        touch()
        return used
    except Exception as error:
        log("bridge dash failed", error)
        return False