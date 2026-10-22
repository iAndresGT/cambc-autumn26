from cambc import game_map
import cambc
from bots import roster
from bots import fightmodel
from bots import dashmap

from bots.common import (  # noqa: F401  (log / ECHO_STDERR are re-exported: draft.py imports log from here)
    SQUAD, ARRIVED_BYTE, ECHO_STDERR, log, _is_dead, _set_flag, safe_move,
    is_away_name, MEM, ally_champions, enemy_champions, walk_blocked, away_mask, DEAD_BYTE,
    distance_field, fresh_field, free_step,
)
from drafting import lookup_codec
import bots.builds as builds

Team = cambc.Team
CT = cambc.ChampionType

# Derived from bots/roster.py (edit the numbers there).
FOCUS_MULTIPLIERS = {ct: s.dmg_mult for ct, s in roster.SPECS.items()}
HEALTH_MULTIPLIERS = {ct: s.hp_mult for ct, s in roster.SPECS.items()}



# Last stats seen for each allied champion type: (strength, focus, health).
# A champion that walks out of vision (e.g. to collect loot) cannot be read any
# more, so we remember what we saw while it was still next to us.
_last_seen = {}
_last_seen_emblems = {}
_last_passives = {}   # name -> (monster, durability, jungle) emblem owned


def emblem_flags(items):
    """(Monster, Durability, Jungle) emblem owned: emblem ids are the odd item ids of each family."""
    return (items[1] + items[3] + items[5] > 0,
            items[13] + items[15] + items[17] > 0,
            items[25] + items[27] + items[29] > 0)


OBSERVE_EVERY = 6      # rounds between two ally scans (stats only change when someone shops)
ALLY_STALE = 12        # an ally seen this recently is not read again

SAVE_WAIT_TURNS = 6         # turns to wait for a safe altar tile before using an unsafe one
_wait_turns = 0
_lethal_fn = None           # (me, rounds) -> bool, registered by camp_fight (avoids a circular import)
_zone_fn = None             # () -> Bitboard of tiles a tribute walk should avoid


def set_tribute_guards(lethal_fn, zone_fn):
    global _lethal_fn, _zone_fn
    _lethal_fn, _zone_fn = lethal_fn, zone_fn

_seen_round = {}       # champion type -> round its stats were last read
_next_scan = 0         # no ally scan before this round
_observed_round = -1   # observe_allies() already ran this round
_own_dirty = True      # own stats must be read again (start / after shopping)


def stats_changed():
    """This champion shopped: read its own stats again on the next observe_allies()."""
    global _observed_round, _own_dirty
    _observed_round = -1
    _own_dirty = True


def observe_allies():
    """Save the details of every ally currently in vision (and ourselves). Call once per turn.

    Max health is stored instead of current health, so a wounded ally does not
    lower the estimate of what the squad can take.

    Strength, focus, health and emblems only change when a champion shops, so
    allies are rescanned every OBSERVE_EVERY rounds (every turn until all of them
    have been seen once) and each one is read at most every ALLY_STALE rounds.
    Reading them is expensive: champions() + 6 calls each.
    """
    global _next_scan, _observed_round, _own_dirty
    rnd = cambc.round_number()
    if rnd == _observed_round:
        return
    _observed_round = rnd
    if rnd < _next_scan and not _own_dirty:
        return                  # nothing is due: own stats only change when shopping
    _own_dirty = False
    me = cambc.me()
    try:
        name = me.champion_name()
        _last_seen[name] = (me.strength(), me.focus(), me.max_health())
        items = me.item_count()
        _last_seen_emblems[name] = builds.count_completed_emblems(items)
        _last_passives[name] = emblem_flags(items)
        _seen_round[name] = rnd
    except Exception:
        pass
    if rnd < _next_scan:
        return
    unseen = [n for n in SQUAD if n not in _last_seen]
    if not unseen:
        _next_scan = rnd + OBSERVE_EVERY
    for ch in ally_champions():
        try:
            name = ch.champion_name()
            if name in _seen_round and rnd - _seen_round[name] < ALLY_STALE:
                continue
            _last_seen[name] = (ch.strength(), ch.focus(), ch.max_health())
            items = ch.item_count()
            _last_seen_emblems[name] = builds.count_completed_emblems(items)
            _last_passives[name] = emblem_flags(items)
            _seen_round[name] = rnd
        except Exception:  # listed but not readable (not in vision): keep the previous snapshot
            pass


def get_ally_emblems(name) -> int:
    """Return the last seen count of completed emblems for an ally."""
    return _last_seen_emblems.get(name, 0)


def _strength_of(name, strength, focus) -> float:
    return strength + FOCUS_MULTIPLIERS.get(name, 0.0) * focus / 8


def _health_of(name, health, focus) -> float:
    return health + HEALTH_MULTIPLIERS.get(name, 0.0) * focus / 8


def damage_and_health(only=None, include_away=False, live=None):
    """Total (damage, health) of the allied squad, including this champion.

    Uses live stats for allies in vision (and refreshes their snapshot), and
    the last saved snapshot for allies we can no longer see. Allies we have
    never seen count as zero. Dead squad members are ignored, and so are away
    ones (hunting / retreating) unless include_away is set.

    only: optional iterable of ChampionType; when given, only those champions
    are counted (e.g. the ones ready to fight).
    live: optional {champion type: current health} for the allies in sight; it replaces
    their max health, so a wounded champion weighs what it really has left.
    """
    observe_allies()

    absent = MEM[DEAD_BYTE] & ((1 << len(SQUAD)) - 1)
    if not include_away:
        absent |= away_mask()
    wanted = None if only is None else set(only)

    t_dmg = 0.0
    t_hth = 0.0
    for i, name in enumerate(SQUAD):
        if absent & (1 << i) or (wanted is not None and name not in wanted):
            continue
        seen = _last_seen.get(name)
        if seen is None:
            continue
        strength, focus, health = seen
        if live is not None and name in live:
            health = min(health, live[name])        # current health of an ally we can see right now
        t_dmg += _strength_of(name, strength, focus)
        t_hth += _health_of(name, health, focus)

    return t_dmg, t_hth


def squad_summary(only=None, include_away=False, live=None, pit=False, pit_name=None):
    """fightmodel.SquadSummary of the allied squad (same filters as damage_and_health).

    Camp fights use this instead of the flat damage/health: it counts emblems (Monster,
    Jungle, Durability) and, per fight length, heals, shields and stuns with their cooldowns.
    Heal / shield champions use base health: their effect is added by the model, not by
    the hp_mult fudge (which stays for PvP in hunt.py).

    pit: island strike. Monsters hit the nearest body, so only one melee stands in the pit
    and the others hold just behind, swapping in as health drops. Every striker's health,
    heals, shields and stuns still count; only the pit melee's basic damage does.
    pit_name: that melee (defaults to the highest-damage one).
    """
    observe_allies()
    absent = MEM[DEAD_BYTE] & ((1 << len(SQUAD)) - 1)
    if not include_away:
        absent |= away_mask()
    wanted = None if only is None else set(only)
    parts = []
    for i, name in enumerate(SQUAD):
        if absent & (1 << i) or (wanted is not None and name not in wanted):
            continue
        seen = _last_seen.get(name)
        if seen is None:
            continue
        strength, focus, health = seen
        if live is not None and name in live:
            health = min(health, live[name])
        spec = roster.spec(name)
        sustain = spec.heal_mult or spec.shield_mult
        mon, dur, jun = _last_passives.get(name, (False, False, False))
        parts.append((_strength_of(name, strength, focus),
                      health if sustain else _health_of(name, health, focus),
                      spec.heal_mult * focus, spec.shield_mult * focus, spec.stun_cast,
                      mon, dur, jun, name, spec.role == "ranged"))
    if pit and len(parts) > 1:
        melee = [n for n, part in enumerate(parts) if not part[9]]
        if len(melee) > 1:
            if pit_name is not None and any(parts[n][8] == pit_name for n in melee):
                keep = next(n for n in melee if parts[n][8] == pit_name)
            else:
                keep = max(melee, key=lambda n: parts[n][0])
            for n in melee:
                if n == keep:
                    continue
                dps, hp, heal, shield, stun, mon, dur, jun, name, ranged = parts[n]
                parts[n] = (0.0, hp, heal, shield, stun, mon, dur, jun, name, ranged)
    summary = fightmodel.SquadSummary()
    for dps, hp, heal, shield, stun, mon, dur, jun, _name, _ranged in parts:
        summary.add(dps, hp, heal=heal, shield=shield, stun=stun, monster=mon, durability=dur, jungle=jun)
    return summary


# ------------------------------------------------------------ saving gems (altars)

GEM_THRESHOLD = 30          # carried gems that are "safe": only the excess counts
PRISM_GEM_THRESHOLD = 42    # Prism's Focus scales with carried gems: tribute a bit later


def gem_hold(name=None):
    """Gems this champion should keep before a tribute is worth the walk."""
    if name is None:
        try:
            name = cambc.me().champion_name()
        except Exception:
            return GEM_THRESHOLD
    return PRISM_GEM_THRESHOLD if name == CT.PRISM else GEM_THRESHOLD
DANGER_FLOOR = 0.05         # danger used when the enemies in vision are not stronger
SAVE_SCORE_THRESHOLD = 0.1  # go and tribute when altar score >= this
FORCE_ALTAR_DISTANCE = 5    # retreating: tribute first if the altar is at most this far (a recall takes 5 turns)

_saving = False             # committed to walk to an altar and tribute
_altar_zone = None          # tiles touching an altar (static)


def enemy_danger():
    """danger_score() of the squad in vision against the enemy champions in vision.

    Never below DANGER_FLOOR, so that carrying plenty of gems close to an altar
    is still worth tributing when no enemy is around.
    """
    damage, health = damage_and_health(include_away=True)
    enemy_damage = 0.0
    enemy_health = 0.0
    for ch in enemy_champions():
        try:
            if not ch.is_alive():
                continue
            name, focus = ch.champion_name(), ch.focus()
            enemy_damage += _strength_of(name, ch.strength(), focus)
            enemy_health += _health_of(name, ch.health(), focus)
        except Exception:  # left vision / died while reading it
            continue
    return max(DANGER_FLOOR,
               lookup_codec.danger_score(damage, health, enemy_damage, enemy_health))


def _dilate(board):
    """Board grown by one tile in all 8 directions (native shifts)."""
    row = board | board.shift_right(1) | board.shift_right(-1)
    return row | row.shift_up(1) | row.shift_up(-1)


def _walk_blocked():
    return walk_blocked(cambc.me())


def is_saving():
    """True while the champion is committed to walk to an altar and tribute."""
    return _saving


def cancel_saving():
    """Give up the walk to the altar (the champion has something more urgent to do)."""
    global _saving, _wait_turns
    _saving = False
    _wait_turns = 0


def save_gems(node, force=False):
    """Walk to an altar and tribute the carried gems when it is worth it.

    node: label of the lookup node the champion is at (the last cleared camp,
    or "S"); its stored nearest altar gives dist_to_altar. Starts when
        altar score = (gems - GEM_THRESHOLD) / dist_to_altar
                      * (max_health / health) * enemy_danger()
    reaches SAVE_SCORE_THRESHOLD, and then keeps going until the bag is empty.

    force: used when retreating. Ignores the score and starts as soon as the
    nearest altar of `node` is no farther than FORCE_ALTAR_DISTANCE (about the
    time a recall takes), otherwise a recall is the better way out.

    Returns True when the champion is busy saving (the caller must skip the rest
    of its turn), False when it should carry on as usual.
    """
    global _saving, _altar_zone, _wait_turns

    me = cambc.me()
    if me.is_submitting_gems():
        return True
    gems = me.gem_count()
    if gems <= 0:
        _saving = False
        return False

    if not _saving:
        tables = lookup_codec.load()
        if not tables:
            return False
        if force:
            nearest = tables.nearest_altar(node)
            if nearest is None or nearest[1] > FORCE_ALTAR_DISTANCE:
                return False
        else:
            hold = gem_hold(me.champion_name())
            if gems <= hold:
                return False        # score = (gems - threshold) * positive factors <= 0: never worth it
            scores = tables.altar_scores(node, gems, hold, me.health(),
                                         me.max_health(), enemy_danger())
            if not scores or max(scores.values()) < SAVE_SCORE_THRESHOLD:
                return False
        _saving = True
        log("tribute started from", node, "gems", gems, "at", me.position(), "force", force)
        _set_flag(ARRIVED_BYTE, False)      # leaving the camp fight

    altars = game_map.altars()
    pos = me.position()
    touching = _adjacent_altar(pos, altars)
    risky = False
    if touching is not None and _lethal_fn is not None:
        risky = _lethal_fn(me, max(1, -(-gems // 10)) + 1)   # tribute ticks + the round it completes
    if touching is not None and (not risky or _wait_turns >= SAVE_WAIT_TURNS):
        _wait_turns = 0
        try:
            me.submit_gems(touching)
        except Exception as error:
            log("submit_gems failed", error)
        return True

    if not me.can_move():
        return True
    blocked = _walk_blocked()
    if _altar_zone is None:
        _altar_zone = _dilate(altars)           # static
    goals = _altar_zone & ~blocked
    if goals.is_empty():
        _saving = False
        return False

    # Careful walk: prefer a path and an altar tile outside every awake monster / enemy reach.
    zone = _zone_fn() if _zone_fn is not None else None
    if zone is not None and not zone.is_empty():
        avoid = zone.copy()
        avoid.set(pos, False)                    # our own tile must stay walkable
        safe_goals = goals & ~zone
        if not safe_goals.is_empty():
            field = fresh_field(pos, blocked | avoid, safe_goals)
            step = field.next_move_from(pos)
            if step is not None:
                _wait_turns = 0
                safe_move(me, step)
                return True
        if _wait_turns < SAVE_WAIT_TURNS:        # no safe way: let the threat pass (monsters go back to sleep)
            _wait_turns += 1
            return True
        # waited long enough: fall through to the plain route

    field, reused = distance_field(pos, blocked, goals, key=("altar",))
    if reused:
        step = free_step(field, pos, blocked)
        if step is None:                    # units in the way: plan again with the current ones
            field = fresh_field(pos, blocked, goals, ("altar",))
            step = field.next_move_from(pos)
    else:
        step = field.next_move_from(pos)
    if step is None:                         # unreachable on foot: dashers cross one-tile holes
        if dashmap.bridge_step(me, blocked, goals, ("altar",)):
            return True
        _saving = False
        return False
    safe_move(me, step)
    return True


def _adjacent_altar(pos, altars):
    """An altar tile within Chebyshev distance 1 of pos, or None."""
    near = cambc.Bitboard()
    near.draw_chebyshev(pos, 1)
    near &= altars
    return None if near.is_empty() else near.positions()[0]


def respawn_round(target):
    """Round at which the camp group at `target` is alive again if cleared now."""
    try:
        timer = game_map.camp(target).camp_group().max_respawn_timer()
    except Exception:
        timer = roster.DEFAULT_RESPAWN
    return cambc.round_number() + timer + 6 # 6 rounds to loot the camp


def unavailable(cleared):
    """Labels in `cleared` ({label: round alive again}) that have not respawned yet."""
    now = cambc.round_number()
    return {label for label, ready in cleared.items() if ready > now}


def islands_enabled():
    """Island camps (dash-only) are planned only when every squad member can dash."""
    return dashmap.squad_can_dash(SQUAD)


ISLAND_BIAS = 1.5     # island loot is worth more than its rate: only dashers can take it, the enemy mostly cannot contest it
STRIKE_WIN = 1.15     # open / plan an island camp only above this fight ratio (one melee pits; the rest swap in)


def strike_value(tables, strike_node, main_node, excluded_isl, excluded_main, margin=1.0):
    """Island camp the dashers should go for on their own, or None.

    Split plan: the dashers take an island while the others work the walkable camps without them.
    It wins when the island rate beats what the dashers add to the main squad:
        rate_island(dashers)  >  margin * (rate_main(full squad) - rate_main(non-dashers)).
    Rates are loot per round (value / (travel + fight time + capture)) from the fight model.
    """
    if not tables.island_labels():
        return None
    dash = [n for n in SQUAD if dashmap.can_dash(n)]
    rest = [n for n in SQUAD if not dashmap.can_dash(n)]
    if not dash or not rest:
        return None
    # One melee stands in the pit; the summary counts only that melee's damage plus everyone's health.
    r_isl, label = tables.best_rate(strike_node, squad_summary(dash, pit=True), excluded_isl,
                                    islands=True, win=STRIKE_WIN)
    if label is None or r_isl <= 0:
        return None
    r_full, _ = tables.best_rate(main_node, squad_summary(include_away=True), excluded_main,
                                 islands=False, limit=10)
    r_rest, _ = tables.best_rate(main_node, squad_summary(rest, include_away=True), excluded_main,
                                 islands=False, limit=10)
    return label if r_isl * ISLAND_BIAS > max(r_full - r_rest, 0.0) * margin else None


def pick_next_target(tables, node, excluded):
    """Best reachable camp from `node` that is not in `excluded`.

    Scored with the fight model (emblems, shields, heals, stuns). Island camps are
    excluded unless the whole squad dashes. Returns (label, (x, y)) or None.
    """
    dmg, hth = damage_and_health()
    excluded = set(excluded)
    if not islands_enabled():
        excluded |= tables.island_labels()
    label = tables.best_camp_from(node, dmg, hth, excluded,
                                  advantage_fn=squad_summary().advantage)
    if label is None:
        return None
    return label, tuple(tables.camp(label)["coords"])