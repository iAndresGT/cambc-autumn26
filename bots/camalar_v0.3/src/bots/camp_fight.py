"""Coordinated camp clearing and capture shared by all champion bots."""
import cambc
from cambc import game_map
from drafting import lookup_codec

CT = cambc.ChampionType
Team = cambc.Team

# Champions that take part in the fight (edit to match the draft).
SQUAD = [CT.RYTH, CT.TAVI, CT.VENDETTA]
FULL_MASK = (1 << len(SQUAD)) - 1
START_FIGHT_THRESHOLD = 0.25  # damage / camp_health - camp_damage / health >= this to start fight

# Shared memory layout (8 bytes available):
ARRIVED_BYTE = 0       # bitmask of squad members in position next to the camp
DEAD_BYTE = 1          # bitmask of dead squad members
MILESTONES_BYTE = 2    # bitmask: bit 0 = Vendetta done (150g), bit 1 = Tavi done (150g), bit 2 = Ryth done (150g)
ROTATION_BYTE = 3      # counter for post-milestone gold camps (0=Vendetta, 1=Tavi, 2=Ryth)

# Slots to cast, in the order of the optimal rotation.
ABILITY_ORDER = {
    CT.RYTH: (0, 1),      # T1: 1xFocus + stun, T2: attack reset
    CT.TAVI: (1, 0),      # T1: 2.2xFocus + stun, T2: attack reset
    CT.VENDETTA: (0,),    # attack reset only
}

# Aggro bias for camp hits
AGGRO_BIAS = {
    CT.RYTH: 0.25,
    CT.VENDETTA: 0.0,
}


# ---------------------------------------------------------------- shared memory

def _my_bit():
    name = cambc.me().champion_name()
    return 1 << SQUAD.index(name) if name in SQUAD else 0


def _set_flag(byte, value):
    bit = _my_bit()
    current = cambc.shared_memory[byte]
    cambc.shared_memory[byte] = (current | bit) if value else (current & ~bit & 0xFF)


def report_dead(dead):
    _set_flag(DEAD_BYTE, dead)
    if dead:
        _set_flag(ARRIVED_BYTE, False)


def safe_move(me, delta):
    """me.move() that never raises.

    The engine raises "Known occupied destination" when the tile turns out to be
    occupied by a unit we had not seen when planning (e.g. an ally revealed by
    vision changing after a dash or an earlier move this turn). The turn must not
    be aborted for that: just report that we did not move.
    """
    try:
        return me.move(delta)
    except Exception:
        return False


_camp_stats_cache = {}
_engaged = set()   # targets whose fight already started (do not stop mid-fight)


def _camp_stats(target):
    """Lookup-table record ({"health", "damage", ...}) of the camp at `target`."""
    key = (target.x, target.y)
    if key not in _camp_stats_cache:
        record = None
        tables = lookup_codec.load()
        if tables:
            for label in tables.camp_labels():
                if tables.camp(label)["coords"] == key:
                    record = tables.camp(label)
                    break
        _camp_stats_cache[key] = record
    return _camp_stats_cache[key]


def squad_ready(target):
    """True when the champions ready next to `target` can start the fight.

    Everyone alive being in position always starts the fight. Otherwise the
    damage / health of only the ready champions is recalculated and compared
    against the camp, like camp_scores(): start when
        damage / camp_health - camp_damage / health >= 0.
    Once started, the fight is not interrupted if the value later drops.
    """
    key = (target.x, target.y)
    if key in _engaged:
        return True

    arrived = cambc.shared_memory[ARRIVED_BYTE]
    dead = cambc.shared_memory[DEAD_BYTE]
    if (arrived | dead) & FULL_MASK == FULL_MASK:
        _engaged.add(key)
        return True

    ready = arrived & ~dead & FULL_MASK
    stats = _camp_stats(target)
    if not ready or stats is None:
        return False

    from bots import helper  # lazy: helper imports this module
    names = [name for i, name in enumerate(SQUAD) if ready & (1 << i)]
    damage, health = helper.damage_and_health(names)
    value = damage / stats["health"] - stats["damage"] / max(health, 1)
    if value < START_FIGHT_THRESHOLD:
        return False
    _engaged.add(key)
    return True


# ------------------------------------------------------------------- grid & state

def tiles_around(position, radius):
    tiles = cambc.Bitboard()
    tiles.draw_chebyshev(position, radius)
    return tiles


def live_camps(target):
    # Visible, alive monsters of the camp group that spawns at `target`.
    spawn_tiles = game_map.camp(target).camp_group().spawn_tiles()
    alive = []
    for camp in cambc.vision.camps():
        try:
            if spawn_tiles.is_set(camp.spawn_position()) and camp.health() > 0:
                camp.position()  # must still be readable: a camp killed or hidden
                alive.append(camp)  # this very turn raises "no visible entity"
        except Exception:
            continue
    return alive


def focused_camp(target):
    camps = live_camps(target)
    if not camps:
        return None
    camps.sort(key=lambda c: (c.health(), c.position().x, c.position().y))
    return camps[0]


def is_cleared(target):
    # Cleared = every spawn tile of the group is visible and no live monster is left.
    spawn_tiles = game_map.camp(target).camp_group().spawn_tiles()
    if not (spawn_tiles & ~cambc.vision.visible_tiles()).is_empty():
        return False  # cannot see the whole group: do not assume it is dead
    return not live_camps(target)


def blocked_tiles(target):
    # Terrain + visible units. Live camps also count as blocked.
    blocked = (game_map.walls() | game_map.holes() | game_map.altars()
               | game_map.spawn_region(Team.ENEMY) | cambc.vision.champion_tiles()
               | cambc.vision.camp_tiles() | cambc.vision.teleport_tiles())
    focus = focused_camp(target)
    if focus is not None:
        blocked.set(focus.position(), True)
    elif target is not None and not is_cleared(target):
        blocked.set(target, True)
    blocked.set(cambc.me().position(), False)
    return blocked


def has_arrived(target):
    me = cambc.me()
    if is_cleared(target):
        return True
    focus = focused_camp(target)
    if focus is None:
        pos = me.position()
        return pos != target and pos.chebyshev_distance(target) <= me.attack_range()
    return me.attack_tiles().is_set(focus.position())


# ------------------------------------------------------------- reward & capture

def designated_capturer(target):
    dead = cambc.shared_memory[DEAD_BYTE]

    def is_alive(name):
        return not bool(dead & (1 << SQUAD.index(name)))

    group = game_map.camp(target).camp_group()
    # 1. Pure gem camps always go to Vendetta
    if group.gold_value() == 0:
        if is_alive(CT.VENDETTA):
            return CT.VENDETTA
        for member in [CT.TAVI, CT.RYTH]:
            if is_alive(member):
                return member
        return CT.VENDETTA

    milestones = cambc.shared_memory[MILESTONES_BYTE]
    vendetta_done = bool(milestones & (1 << SQUAD.index(CT.VENDETTA)))
    tavi_done = bool(milestones & (1 << SQUAD.index(CT.TAVI)))
    ryth_done = bool(milestones & (1 << SQUAD.index(CT.RYTH)))

    # Phase 1: Milestone priority (Vendetta -> Tavi -> Ryth)
    if not vendetta_done and is_alive(CT.VENDETTA):
        return CT.VENDETTA
    if not tavi_done and is_alive(CT.TAVI):
        return CT.TAVI
    if not ryth_done and is_alive(CT.RYTH):
        return CT.RYTH

    # Phase 2: Post-milestone round-robin (Vendetta -> Tavi -> Ryth)
    rotation_order = [CT.VENDETTA, CT.TAVI, CT.RYTH]
    idx = cambc.shared_memory[ROTATION_BYTE] % len(rotation_order)
    candidate = rotation_order[idx]
    if is_alive(candidate):
        return candidate
    for alt in rotation_order:
        if is_alive(alt):
            return alt
    return candidate


def on_capture_complete(me, target):
    group = game_map.camp(target).camp_group()
    name = me.champion_name()
    milestones = cambc.shared_memory[MILESTONES_BYTE]

    if group.gold_value() > 0:
        v_done = bool(milestones & (1 << SQUAD.index(CT.VENDETTA)))
        t_done = bool(milestones & (1 << SQUAD.index(CT.TAVI)))
        r_done = bool(milestones & (1 << SQUAD.index(CT.RYTH)))

        if name == CT.VENDETTA and not v_done:
            if me.gold_count() >= 150:
                cambc.shared_memory[MILESTONES_BYTE] |= (1 << SQUAD.index(CT.VENDETTA))
        elif name == CT.TAVI and not t_done:
            # Tavi buys Bruiser in the field and completes milestone
            if me.gold_count() >= 150:
                try:
                    me.buy(cambc.ItemType.POWER_SHARD_OF_STRENGTH, 5)
                except Exception:
                    pass
                cambc.shared_memory[MILESTONES_BYTE] |= (1 << SQUAD.index(CT.TAVI))
        elif name == CT.RYTH and not r_done:
            if me.gold_count() >= 150:
                cambc.shared_memory[MILESTONES_BYTE] |= (1 << SQUAD.index(CT.RYTH))
        else:
            # Post-milestone round-robin increment
            cambc.shared_memory[ROTATION_BYTE] = (cambc.shared_memory[ROTATION_BYTE] + 1) % 256


# ----------------------------------------------------------------------- combat

def _in_range(camps, tiles):
    for camp in camps:
        try:
            if tiles.is_set(camp.position()):
                return camp
        except Exception:  # camp died / left vision after the list was built
            continue
    return None


def _attack(me, camps):
    if not me.can_attack():
        return False
    camp = _in_range(camps, me.attack_tiles())
    if camp is None:
        return False
    try:
        me.attack(camp)
    except Exception:
        return False
    return True


def _cast(me, camps):
    if not me.can_cast():
        return
    for slot in ABILITY_ORDER.get(me.champion_name(), ()):
        ability = me.abilities()[slot]
        if not ability.is_ready():
            continue
        try:
            if ability.is_attack_reset():
                if not me.can_attack():
                    ability.use()
                    _attack(me, camps)
            else:
                camp = _in_range(camps, ability.valid_tiles())
                if camp is not None:
                    ability.use(camp.position() if ability.can_target_ground() else camp)
        except Exception:
            pass
        return


def _set_aggro_priority(me):
    bias = AGGRO_BIAS.get(me.champion_name())
    if bias is not None:
        me.set_priority(int(100 * (me.health() / me.max_health() + bias)))


def _fight(me, target):
    camps = live_camps(target)
    if not camps:
        return
    camps.sort(key=lambda c: (c.health(), c.position().x, c.position().y))
    focus = camps[0]

    # In-combat step: if focus is not in attack range, step closer if possible
    if me.can_move() and not me.attack_tiles().is_set(focus.position()):
        blocked = blocked_tiles(target)
        goals = tiles_around(focus.position(), me.attack_range()) & ~blocked
        if not goals.is_empty():
            field = cambc.DistanceField()
            field.compute(blocked, goals, cambc.Bitboard())
            step = field.next_move_from(me.position())
            if step is not None:
                safe_move(me, step)

    _attack(me, camps)
    _cast(me, camps)


def clear_camp(target):
    """Call every turn when in target vicinity.

    Handles both fighting monsters and waiting on spawn for reward capture.
    Returns True once the camp is completely cleared and captured (or safe to advance).
    """
    me = cambc.me()

    # Phase 1: Living monsters exist
    if not is_cleared(target):
        _set_flag(ARRIVED_BYTE, True)
        _set_aggro_priority(me)
        if squad_ready(target):
            try:
                _fight(me, target)
            except Exception:  # never abort the turn for a stale camp / blocked step
                pass
        return False

    # Monsters are dead: unflag arrival so squad does not deadlock on next camp
    _set_flag(ARRIVED_BYTE, False)
    _engaged.discard((target.x, target.y))

    group = game_map.camp(target).camp_group()
    spawn_tiles = group.spawn_tiles()
    capturer = designated_capturer(target)

    # Phase 2: Non-capturers step off spawn tiles and proceed immediately
    if me.champion_name() != capturer:
        if spawn_tiles.is_set(me.position()) and me.can_move():
            blocked = blocked_tiles(target)
            step_off = tiles_around(me.position(), 1) & ~spawn_tiles & ~blocked
            if not step_off.is_empty():
                step = step_off.positions()[0] - me.position()
                safe_move(me, step)
        return True

    # Phase 3: Designated capturer handles 5-round countdown
    if isinstance(group.state(), game_map.CampGroupRespawning):
        on_capture_complete(me, target)
        return True

    # Move onto spawn tile if not already there
    if not spawn_tiles.is_set(me.position()):
        if me.can_move():
            blocked = blocked_tiles(target)
            goals = spawn_tiles & ~blocked
            if goals.is_empty():
                goals = spawn_tiles
            field = cambc.DistanceField()
            field.compute(blocked, goals, cambc.Bitboard())
            step = field.next_move_from(me.position())
            if step is not None:
                safe_move(me, step)
        return False

    # Standing on spawn tile waiting for capture completion
    return False