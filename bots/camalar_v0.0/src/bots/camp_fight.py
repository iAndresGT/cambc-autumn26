"""Coordinated camp clearing shared by all champion bots."""
import cambc
from cambc import game_map

CT = cambc.ChampionType

# Champions that take part in the fight (edit to match the draft).
SQUAD = [CT.RYTH, CT.TAVI, CT.VENDETTA]
FULL_MASK = (1 << len(SQUAD)) - 1

# Shared memory layout (8 bytes available): one bit per squad member.
ARRIVED_BYTE = 0  # bit set = in position next to the camp
DEAD_BYTE = 1     # bit set = dead (the squad does not wait for it)

# Slots to cast, in the order of the optimal rotation (Excel, sheet "Rotacion optima").
# One cast per turn: the first ready slot of the list. Dash / heal do nothing
# against a camp, so they are not listed.
ABILITY_ORDER = {
    CT.RYTH: (0, 1),      # T1: 1xFocus + stun, T2: attack reset
    CT.TAVI: (1, 0),      # T1: 2.2xFocus + stun, T2: attack reset
    CT.VENDETTA: (0,),    # attack reset only
}

# Melee champions stand at distance 1 and compete for the camp's aggro. On equal
# distance the camp hits the first champion in turn order, which is decided by
# priority. Priority = health fraction + bias, so the champion with the best
# (biased) health acts first and takes the hits. Ryth has a bias to be the main
# tank; once his health fraction drops 0.25 below Vendetta's, Vendetta takes over.
# Ranged champions are not listed: they stand farther away and are never the nearest.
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
    # Call every turn from play_turn, so the squad never waits for a dead champion.
    _set_flag(DEAD_BYTE, dead)
    if dead:
        _set_flag(ARRIVED_BYTE, False)


def squad_ready():
    arrived = cambc.shared_memory[ARRIVED_BYTE]
    dead = cambc.shared_memory[DEAD_BYTE]
    return (arrived | dead) & FULL_MASK == FULL_MASK


# ------------------------------------------------------------------- camp state

def live_camps(target):
    # Visible, alive monsters of the camp group that spawns at `target`.
    spawn_tiles = game_map.camp(target).camp_group().spawn_tiles()
    return [camp for camp in cambc.vision.camps()
            if spawn_tiles.is_set(camp.spawn_position()) and camp.health() > 0]


def is_cleared(target):
    # Cleared = every spawn tile of the group is visible and no live monster is left.
    spawn_tiles = game_map.camp(target).camp_group().spawn_tiles()
    if not (spawn_tiles & ~cambc.vision.visible_tiles()).is_empty():
        return False  # cannot see the whole group: do not assume it is dead
    return not live_camps(target)


# ----------------------------------------------------------------------- combat

def _in_range(camps, tiles):
    for camp in camps:
        if tiles.is_set(camp.position()):
            return camp
    return None


def _attack(me, camps):
    if not me.can_attack():
        return False
    camp = _in_range(camps, me.attack_tiles())
    if camp is None:
        return False
    try:
        me.attack(camp)
    except Exception:  # cambc.Error; the bot validator only allows builtin exception types
        return False
    return True


def _cast(me, camps):
    if not me.can_cast():
        return
    for slot in ABILITY_ORDER.get(me.champion_name(), ()):
        ability = me.abilities()[slot]
        if not ability.is_ready():
            continue
        # Only the first ready slot is tried: never reorder the rotation.
        try:
            if ability.is_attack_reset():
                # A reset is only worth it after the basic attack of this turn.
                if not me.can_attack():
                    ability.use()
                    _attack(me, camps)
            else:
                camp = _in_range(camps, ability.valid_tiles())
                if camp is not None:
                    # Ground-targeted spells take a tile, the others take the unit.
                    ability.use(camp.position() if ability.can_target_ground() else camp)
        except Exception:
            pass  # e.g. a spell that excludes walking, on the turn we walked
        return


def _set_aggro_priority(me):
    bias = AGGRO_BIAS.get(me.champion_name())
    if bias is not None:
        me.set_priority(int(100 * (me.health() / me.max_health() + bias)))


def _fight(me, target):
    camps = live_camps(target)
    # Focus fire: everybody sorts the same way, so everybody picks the same target.
    camps.sort(key=lambda c: (c.health(), c.position().x, c.position().y))
    _attack(me, camps)  # basic attack first, so an attack reset gives a 2nd one
    _cast(me, camps)


def clear_camp(target):
    """Call every turn while in position next to the camp at `target`.

    Waits (without waking the camp) until the whole squad is in position, then
    fights. Returns True once the camp is dead.
    """
    me = cambc.me()

    if is_cleared(target):
        _set_flag(ARRIVED_BYTE, False)
        return True

    _set_flag(ARRIVED_BYTE, True)
    _set_aggro_priority(me)  # applies from the next round, so set it before the first hit

    if squad_ready():
        _fight(me, target)
        if is_cleared(target):
            _set_flag(ARRIVED_BYTE, False)
            return True
    return False