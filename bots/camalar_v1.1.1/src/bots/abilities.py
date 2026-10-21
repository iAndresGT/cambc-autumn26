"""Generic ability planner shared by camp_fight.py and hunt.py.

Covers the kinds the old ABILITY_ORDER table could not: shields, heals, combat
dashes, stun targeting, splash / kill-first targeting, altar locks.
Damage / area / stun / attack-reset casting stays in camp_fight._cast and
hunt._cast_spells (already generic); is_fight_spell() tells them what to leave out.

Imports only common + roster (no cycle). Every function is exception-safe and
returns True only when it really spent a cast / consumable.
"""
import cambc
from cambc import game_map

from bots.common import (
    Team, log, touch, walk_blocked, dash_blocked, ally_champions, enemy_champions,
)
from bots import roster

_spawn = None


def _ready(me, pred):
    for ab in me.abilities():
        try:
            if ab.is_ready() and pred(ab):
                return ab
        except Exception:
            continue
    return None


def is_fight_spell(ab):
    """True for abilities camp_fight/hunt cast on a target (damage, area, stun)."""
    try:
        return not (ab.is_attack_reset() or ab.is_dash() or ab.is_shield() or ab.is_heal())
    except Exception:
        return False


def dash_damages(ab):
    """Dash whose landing hurts (Heart of Ruin): modifier > 0."""
    try:
        return float(getattr(ab.info(), "modifier", 0.0)) > 0
    except Exception:
        return False


# ---------------------------------------------------------------- shield

def try_shield(me, threats):
    """threats: [(pos, attack_range, damage)]. Cast a shield when something can hit us soon."""
    if not me.can_cast():
        return False
    ab = _ready(me, lambda a: a.is_shield())
    if ab is None:
        return False
    try:
        if me.buffs().has_shield():
            return False
        pos = me.position()
        if not any(dmg > 0 and pos.chebyshev_distance(p) <= reach + 2 for p, reach, dmg in threats):
            return False
        if ab.use():
            touch()
            return True
    except Exception as error:
        log("shield failed", error)
    return False


# ------------------------------------------------------------------ heal

def try_heal(me):
    """Heal the ally that gains the most (Willow). Skips full-health allies and the spawn."""
    global _spawn
    if not me.can_cast():
        return False
    ab = _ready(me, lambda a: a.is_heal())
    if ab is None:
        return False
    try:
        if _spawn is None:
            _spawn = game_map.spawn_region(Team.ALLY)
        tiles, full, best = ab.valid_tiles(), ab.heal_amount(), None
        mine = me.position()
        for ch in ally_champions():
            try:
                cp = ch.position()
                # "another allied champion": the list can include the caster itself
                if cp == mine or not ch.is_alive() or not tiles.is_set(cp) or _spawn.is_set(cp):
                    continue
                amt = ab.heal_amount(ch)
                frac = ch.health() / max(ch.max_health(), 1)
                if amt >= 0.4 * full or frac < 0.5:
                    score = amt * (2 - frac)
                    if ch.champion_name() in (cambc.ChampionType.CASSI, cambc.ChampionType.ISSAC):
                        score *= 1.25               # they die together
                    if best is None or score > best[0]:
                        best = (score, ch)
            except Exception:
                continue
        if best is not None and ab.use(best[1]):
            touch()
            return True
    except Exception as error:
        log("heal failed", error)
    return False


# ----------------------------------------------------------- combat dash

def try_combat_dash(me, targets):
    """Dash whose landing AoE hurts (Heart of Ruin). targets: [Vec2] of enemies / monsters.

    Lands only when a legal tile strictly out-hits the current tile (radius 1). Standing
    next to the pack already and dashing sideways wasted the nuke.
    """
    if not targets or not me.can_cast():
        return False
    ab = _ready(me, lambda a: a.is_dash() and dash_damages(a))
    if ab is None:
        return False
    try:
        pos = me.position()
        if not any(pos.chebyshev_distance(p) <= 3 for p in targets):
            return False

        def hits(tile):
            return sum(1 for p in targets if tile.chebyshev_distance(p) <= 1)

        best, best_n = pos, hits(pos)
        landings = dash_blocked(pos).reachable_tiles(pos, 2) & ~walk_blocked(me)
        landings.set(pos, False)
        for tile in landings.positions():
            n = hits(tile)
            if n > best_n:
                best, best_n = tile, n
        if best != pos and best_n > 0 and ab.use(best):
            touch()
            return True
    except Exception as error:
        log("combat dash failed", error)
    return False


def try_support(me, threats, targets):
    """Shield when threatened, else the combat dash. One cast per turn."""
    if try_shield(me, threats):
        return True
    if roster.spec(me.champion_name()).combat_dash:
        return try_combat_dash(me, targets)
    return False


# ------------------------------------------------------------- targeting

def kill_first_order(me, camps):
    """Stable reorder: monsters in reach that one basic attack kills come first (Vendetta)."""
    try:
        tiles, dmg = me.attack_tiles(), me.strength()
    except Exception:
        return camps

    def key(c):
        try:
            return 0 if (tiles.is_set(c.position()) and c.health() <= dmg) else 1
        except Exception:
            return 1
    return sorted(camps, key=key)


def _unit_pos(u):
    pos = getattr(u, "pos", None)
    return u.position() if pos is None else pos


def best_splash_target(me, units):
    """In-reach unit with the most other units within radius 1 (Varg's splash).

    Works for camp objects (.position) and hunt snapshots (.pos).
    """
    try:
        tiles = me.attack_tiles()
    except Exception:
        return None
    posed = []
    for u in units:
        try:
            posed.append((u, _unit_pos(u)))
        except Exception:
            continue
    best, best_n = None, -1
    for u, p in posed:
        try:
            if not tiles.is_set(p):
                continue
            n = 0
            for _, q in posed:
                if q != p and q.chebyshev_distance(p) <= 1:
                    n += 1
            if n > best_n:
                best, best_n = u, n
        except Exception:
            continue
    return best


def stun_priority(u):
    """Sort key for stun / damaging-stun targets.

    Channelling first (a stun or a hit cancels recall; stun cancels tribute), then
    units the stun actually lands on, then gems, then damage. Marcella is last among
    otherwise equal targets: she is stun-immune, but a damaging stun still hurts her.
    """
    immune = getattr(u, "name", None) == cambc.ChampionType.MARCELLA
    channelling = getattr(u, "tributing", False) or getattr(u, "recalling", False)
    return (1 if channelling else 0,
            0 if immune else 1,
            getattr(u, "gems", 0),
            getattr(u, "dps", 0))


# ------------------------------------------------------------ altar lock

def want_altar_lock(me):
    """Buy one (10g) when none is carried."""
    try:
        lock = cambc.ConsumableType.ALTAR_LOCK
        return me.consumables()[lock].count() == 0 and me.can_buy(lock)
    except Exception:
        return False


def try_altar_lock(me):
    """Place our lock on an altar (within 2 tiles) next to an enemy that is tributing: cancels it."""
    try:
        lock = me.consumables()[cambc.ConsumableType.ALTAR_LOCK]
        if lock.count() <= 0:
            return False
        pos = me.position()
        near = cambc.Bitboard()
        near.draw_chebyshev(pos, 2)
        near &= game_map.altars()
        if near.is_empty():
            return False
        for ch in enemy_champions():
            try:
                if not ch.is_alive() or not ch.is_submitting_gems():
                    continue
                cp = ch.position()
                for altar in near.positions():
                    if cp.chebyshev_distance(altar) <= 1 and not cambc.vision.has_altar_lock(altar):
                        if lock.use(altar):
                            touch()
                            log("ALTAR LOCK placed at", altar)
                            return True
            except Exception:
                continue
    except Exception as error:
        log("altar lock failed", error)
    return False
