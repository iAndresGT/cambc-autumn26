"""Constants and tiny helpers shared by helper.py and camp_fight.py.

Keeping them here removes the circular import between the two modules
(helper needs the squad bytes, camp_fight needs helper's squad statistics).
"""
import sys

import cambc
from cambc import game_map

from bots.builds import BUILDS

CT = cambc.ChampionType
Team = cambc.Team

CD = cambc.ChampionDraft

# Draft order -> bodies it creates. draft.py reads this same list.
ROSTER = [
    (CD.RYTH,            (CT.RYTH,)),
    (CD.TAVI,            (CT.TAVI,)),
    (CD.VENDETTA,        (CT.VENDETTA,)),
    (CD.CASSI_AND_ISSAC, (CT.CASSI, CT.ISSAC)),
    (CD.STELLAR,         (CT.STELLAR,)),
]

# Who captures first, best first. Champions not in the squad are skipped.
CAPTURE_PRIORITY = [CT.VENDETTA, CT.ISSAC, CT.TAVI, CT.RYTH, CT.STELLAR, CT.CASSI]

SQUAD = []       # filled in place, NEVER rebound (other modules import this list object)
MAX_BODIES = 6   # one bit per champion; bits 6-7 of the DEAD/MILESTONES/UNSYNC bytes hold AWAY flags

BUILD = BUILDS

# Shared memory layout (8 bytes available, one bit per squad member in the flag bytes):
ARRIVED_BYTE = 0     # bitmask: squad members standing on a valid attack tile of TARGET_ID (recomputed every turn)
DEAD_BYTE = 1        # bits 0-5: dead squad members. Bit 6 / 7: AWAY of squad index 0 / 1
MILESTONES_BYTE = 2  # bits 0-5: bit i = squad member i completed its 150g emblem milestone. Bit 6 / 7: AWAY idx 2 / 3
UNSYNC_BYTE = 3      # bits 0-5: unsynced squad members. Bit 6 / 7: AWAY idx 4 / 5
TARGET_ID_BYTE = 4   # camp index the squad is fighting now. NONE = the leader must pick
CAPTURE_ID_BYTE = 5  # camp index waiting to be captured. NONE = none
CAPTURER_BYTE = 6    # bits 0-2: SQUAD index of the capturer (7 = none); bits 3-7: plan sequence (1..31, 0 = not started)
HUNT_ZONE_BYTE = 7   # 0 = no hunt, else (8x8 cell index) + 1 where enemies were seen (see zone_encode)
AWAY_BYTES = (DEAD_BYTE, MILESTONES_BYTE, UNSYNC_BYTE)   # AWAY of index i: byte i // 2, bit 6 + i % 2
# Bits 6-7 of ARRIVED_BYTE (squad masks only use bits 0-5; every "ARRIVED = 0" write clears them):
REPLAN_REQUEST_BIT = 0x80   # someone asks the leader to drop TARGET_ID and pick another camp
REPLANNED_BIT = 0x40        # the last TARGET_ID change was a re-plan: the old camp was NOT killed

# Champions do not start / continue a fight, and camps are re-planned, this close to the enemy spawn.
ENEMY_BASE_RADIUS = 16      # Chebyshev distance to the enemy spawn region

NONE = 255           # "no value" marker for TARGET_ID / CAPTURE_ID / CAPTURER


def _drafted():
    """ChampionDrafts this team actually owns, best source first."""
    try:                                    # real final picks (also covers random fill-ins)
        mine = list(cambc.draft.current_draft(Team.ALLY))
        if mine:
            return mine
    except Exception:
        pass
    try:                                    # fallback: first n of the roster
        n = int(cambc.draft.team_size())
        return [d for d, _ in ROSTER[:n]]
    except Exception:
        return [d for d, _ in ROSTER]


def init_squad():
    """Idempotent. Call at the start of every bot's turn."""
    if SQUAD:
        return
    mine = set(_drafted())
    # ROSTER order, not pick order: every bot instance must compute the same indices.
    SQUAD[:] = [c for d, bodies in ROSTER if d in mine for c in bodies]
    assert len(SQUAD) <= MAX_BODIES


def full_mask():
    return (1 << len(SQUAD)) - 1

# Set to True to also echo logs to stderr, which `cambc run` shows live in the
# terminal as "team X: ...". With False they only go to team-X.stdout in the replay bundle.
ECHO_STDERR = False


def log(*args):
    """Shared logger. Tags each line with the champion (or DRAFT before it exists)."""
    try:
        tag = CT.to_string(cambc.me().champion_name()).split(".")[-1] + " r%d" % cambc.round_number()
    except Exception:
        tag = "DRAFT"
    print(f"[{tag}]", *args, flush=True)
    if ECHO_STDERR:
        print(f"[{tag}]", *args, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- shared memory

def my_index():
    """SQUAD index of this champion, or NONE if it is not part of the squad."""
    name = cambc.me().champion_name()
    return SQUAD.index(name) if name in SQUAD else NONE


def _my_bit():
    index = my_index()
    return 1 << index if index != NONE else 0


def _set_flag(byte, value):
    """Set or clear this champion's bit in a shared memory byte."""
    bit = _my_bit()
    current = cambc.shared_memory[byte]
    cambc.shared_memory[byte] = ((current | bit) if value else (current & ~bit)) & 0xFF


def _is_dead(name) -> bool:
    if name not in SQUAD:
        return False
    return bool(cambc.shared_memory[DEAD_BYTE] & (1 << SQUAD.index(name)))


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


_enemy_spawn = None     # enemy spawn region (static: cached)


def near_enemy_base(pos, radius=ENEMY_BASE_RADIUS):
    """True when `pos` is within `radius` (Chebyshev) of the enemy spawn region."""
    global _enemy_spawn
    if _enemy_spawn is None:
        _enemy_spawn = game_map.spawn_region(Team.ENEMY)
    area = cambc.Bitboard()
    area.draw_chebyshev(pos, radius)
    return not (area & _enemy_spawn).is_empty()


# ------------------------------------------------- packed CAPTURER / PLAN_SEQ byte

def get_capturer():
    """SQUAD index of the capturer, NONE (255) when unset."""
    v = cambc.shared_memory[CAPTURER_BYTE] & 7
    return NONE if v == 7 else v


def set_capturer(index):
    """index may be NONE."""
    mem = cambc.shared_memory
    mem[CAPTURER_BYTE] = (mem[CAPTURER_BYTE] & 0xF8) | (7 if index == NONE else index)


def get_plan_seq():
    return cambc.shared_memory[CAPTURER_BYTE] >> 3


def bump_plan_seq():
    """1..31, never 0 once started."""
    mem = cambc.shared_memory
    mem[CAPTURER_BYTE] = (mem[CAPTURER_BYTE] & 7) | ((get_plan_seq() % 31 + 1) << 3)


# ------------------------------------------------------------------ AWAY flags

def _away_slot(index):
    return AWAY_BYTES[index // 2], 1 << (6 + index % 2)


def is_away(index=None):
    """AWAY flag of a squad index (None = this champion)."""
    index = my_index() if index is None else index
    if index == NONE or index >= len(SQUAD):
        return False
    byte, bit = _away_slot(index)
    return bool(cambc.shared_memory[byte] & bit)


def set_away(value, index=None):
    """Read-modify-write of ONE AWAY bit."""
    index = my_index() if index is None else index
    if index == NONE or index >= len(SQUAD):
        return
    byte, bit = _away_slot(index)
    cur = cambc.shared_memory[byte]
    cambc.shared_memory[byte] = ((cur | bit) if value else (cur & ~bit)) & 0xFF


def away_mask():
    """Bit i = squad index i is away (bits 0-5, like the other masks)."""
    mask = 0
    for i in range(len(SQUAD)):
        if is_away(i):
            mask |= 1 << i
    return mask


def is_away_name(name):
    return name in SQUAD and is_away(SQUAD.index(name))


def is_absent(name):
    """Dead or away: not part of the camp team right now."""
    return _is_dead(name) or is_away_name(name)


# ------------------------------------------------------------------ hunt zone

def _zone_width():
    return (game_map.width() + 7) // 8


def zone_encode(pos):
    """Vec2 -> 8x8 cell number + 1."""
    return (pos.y >> 3) * _zone_width() + (pos.x >> 3) + 1


def zone_decode(value):
    """Centre Vec2 of the 8x8 cell (clamped to the map). May be a wall."""
    w = _zone_width()
    cell = value - 1
    x = min((cell % w) * 8 + 4, game_map.width() - 1)
    y = min((cell // w) * 8 + 4, game_map.height() - 1)
    return cambc.Vec2(x, y)


def get_zone():
    """Raw byte, 0 = none."""
    return cambc.shared_memory[HUNT_ZONE_BYTE]


def set_zone(pos):
    cambc.shared_memory[HUNT_ZONE_BYTE] = zone_encode(pos)


def clear_zone():
    cambc.shared_memory[HUNT_ZONE_BYTE] = 0
