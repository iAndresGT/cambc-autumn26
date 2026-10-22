"""Constants and tiny helpers shared by helper.py and camp_fight.py.

Keeping them here removes the circular import between the two modules
(helper needs the squad bytes, camp_fight needs helper's squad statistics).
"""
import sys

import cambc
from cambc import game_map

from bots.builds import BUILDS
from bots import roster

CT = cambc.ChampionType
Team = cambc.Team

CD = cambc.ChampionDraft

# Draft order -> bodies it creates. draft.py reads this same list.
ROSTER = roster.draft_roster()

# Who captures first, best first. Champions not in the squad are skipped.
CAPTURE_PRIORITY = roster.capture_priority()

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
ENEMY_BASE_RADIUS = 8      # Chebyshev distance to the enemy spawn region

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
    SQUAD[:] = [c for d in roster.PICK_ORDER if d in mine for c in roster.PICKS[d]]
    assert len(SQUAD) <= MAX_BODIES


def full_mask():
    return (1 << len(SQUAD)) - 1


# ------------------------------------------------------------ fuel-saving caches
#
# Every Python bytecode costs ~100 fuel here and a champion has 2.5M per turn, so
# the hot paths (shared memory, terrain masks, camp groups, vision queries) are
# cached. Two lifetimes:
#   * static: map data (terrain, camp groups, spawn regions) never changes;
#   * per turn: new_turn() clears everything; touch() clears what depends on
#     where this champion stands / what it sees, and must be called after every
#     action that changes that (move, dash, attack, cast).

class _Mem:
    """Local copy of the team shared memory, refreshed once per turn (new_turn).

    Bots play one after another, so nobody else writes during our turn: reading the
    local copy is exact and every write goes through to the real memory as well.
    """
    __slots__ = ("buf", "size")

    def __init__(self):
        self.size = 0
        self.buf = bytearray(0)

    def refresh(self):
        if not self.size:
            self.size = len(cambc.shared_memory)
            self.buf = bytearray(self.size)
        cambc.shared_memory.read(0, self.buf)

    def __getitem__(self, index):
        return self.buf[index]

    def __setitem__(self, index, value):
        self.buf[index] = value
        cambc.shared_memory[index] = value

    def __len__(self):
        return self.size

    def __iter__(self):
        return iter(self.buf)


MEM = _Mem()
_memo = {}          # per turn
_vis = {}           # per turn, cleared again by touch()


def new_turn():
    """First thing of every champion turn."""
    MEM.refresh()
    _memo.clear()
    _vis.clear()


def touch():
    """The champion moved / attacked / cast: whatever it sees may have changed."""
    if _vis:
        _vis.clear()


def memo(key, build, store=_memo):
    value = store.get(key)
    if value is None:
        value = store[key] = build()
    return value


def vmemo(key, build):
    """Like memo(), cleared by touch() too."""
    return memo(key, build, _vis)


_terrain = None     # walls | holes | altars | enemy spawn (static, NEVER mutate)
_dash_terrain = None


def terrain_blocked():
    global _terrain
    if _terrain is None:
        _terrain = (game_map.walls() | game_map.holes() | game_map.altars()
                    | game_map.spawn_region(Team.ENEMY))
    return _terrain


def dash_terrain():
    global _dash_terrain
    if _dash_terrain is None:
        _dash_terrain = game_map.walls() | game_map.altars() | game_map.spawn_region(Team.ENEMY)
    return _dash_terrain


def champion_tiles():
    return vmemo("ct", cambc.vision.champion_tiles)


def camp_tiles():
    return vmemo("kt", cambc.vision.camp_tiles)


def visible_tiles():
    return vmemo("vt", cambc.vision.visible_tiles)


def _dynamic_blocked():
    return vmemo("db", lambda: champion_tiles() | camp_tiles() | cambc.vision.teleport_tiles())


def walk_blocked(me=None):
    """Fresh Bitboard of the tiles a walker cannot enter (own tile excluded)."""
    blocked = terrain_blocked() | _dynamic_blocked()
    blocked.set((me or cambc.me()).position(), False)
    return blocked


def dash_blocked(pos):
    """Fresh Bitboard of the tiles a dash cannot cross (own tile excluded)."""
    obstacles = dash_terrain() | champion_tiles() | camp_tiles()
    obstacles.set(pos, False)
    return obstacles


FIELD_NEAR = 8          # a reused distance field is only trusted farther than this from the goals
FIELD_TTL = 25          # rounds a stored distance field may be reused
_fields = {}            # key -> (DistanceField, round it was computed)


def distance_field(pos, blocked, goals, key=None):
    """(field, reused): distances to `goals` around `blocked`, valid at least from `pos`.

    A DistanceField costs 100k fuel just to set up plus ~4k per step of distance, so
    two savings: the search stops as soon as it reaches `pos` (compute_to), and with a
    `key` the field of an earlier turn is reused while the champion is still far from
    the goals (walking to the same camp / altar / tile): the terrain is the same, only
    the units on the way may have moved. `reused` fields must be walked with
    free_step() (units are checked there) and recomputed when that fails.
    """
    now = cambc.round_number()
    if key is not None:
        entry = _fields.get(key)
        if entry is not None and now - entry[1] <= FIELD_TTL:
            dist = entry[0].get(pos)
            if FIELD_NEAR < dist < 65535:
                return entry[0], True
    return fresh_field(pos, blocked, goals, key), False


def fresh_field(pos, blocked, goals, key=None):
    field = cambc.DistanceField()
    stop = cambc.Bitboard()
    stop.set(pos)
    field.compute_to(blocked, goals, stop, cambc.Bitboard())
    if key is not None:
        _fields[key] = (field, cambc.round_number())
    return field


def free_step(field, pos, blocked):
    """First optimal step of `field` from `pos` whose tile is not in `blocked` (None if none)."""
    for delta in field.next_moves_from(pos):
        if not blocked.is_set(pos + delta):
            return delta
    return None


def enemy_champions():
    """Visible enemy champions (list is shared: do not mutate)."""
    return vmemo("ec", lambda: cambc.vision.champions(Team.ENEMY))


def ally_champions():
    return vmemo("ac", lambda: cambc.vision.champions(Team.ALLY))


# vision.camps() costs ~15k fuel PER visible camp (measured), so the list is read once per
# standing position and turn. Entries can be dead monsters afterwards: callers already
# check health() / catch the "no visible entity" error.
def all_camps():
    pos = cambc.me().position()
    return memo(("camps", pos.x, pos.y), cambc.vision.camps)


_camp_static = {}       # spawn (x, y) -> (strength, attack_range, spawn Vec2): fixed per monster


def camp_static(camp):
    """(key, strength, attack_range, spawn position) of a monster. Each field costs 2-6k fuel
    to read, and none of them ever changes (monsters never leave their spawn tile)."""
    spawn = camp.spawn_position()
    key = (spawn.x, spawn.y)
    info = _camp_static.get(key)
    if info is None:
        info = _camp_static[key] = (camp.strength(), camp.attack_range(), spawn)
    return key, info[0], info[1], info[2]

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

_my_name = None     # the champion type of this bot instance never changes
_my_idx = NONE


def my_index():
    """SQUAD index of this champion, or NONE if it is not part of the squad."""
    global _my_name, _my_idx
    if _my_name is None:
        name = cambc.me().champion_name()
        if not SQUAD:
            return NONE                 # squad not built yet: do not cache
        _my_name = name
        _my_idx = SQUAD.index(name) if name in SQUAD else NONE
    return _my_idx


def _my_bit():
    index = my_index()
    return 1 << index if index != NONE else 0


def _set_flag(byte, value):
    """Set or clear this champion's bit in a shared memory byte."""
    bit = _my_bit()
    current = MEM[byte]
    new = ((current | bit) if value else (current & ~bit)) & 0xFF
    if new != current:                  # no engine call when nothing changes
        MEM[byte] = new


def _is_dead(name) -> bool:
    if name not in SQUAD:
        return False
    return bool(MEM[DEAD_BYTE] & (1 << SQUAD.index(name)))


def safe_move(me, delta):
    """me.move() that never raises.

    The engine raises "Known occupied destination" when the tile turns out to be
    occupied by a unit we had not seen when planning (e.g. an ally revealed by
    vision changing after a dash or an earlier move this turn). The turn must not
    be aborted for that: just report that we did not move.
    """
    try:
        moved = me.move(delta)
    except Exception:
        return False
    touch()
    return moved


_near_base = {}         # (x, y, radius) -> bool (static: the enemy spawn never moves)


def near_enemy_base(pos, radius=ENEMY_BASE_RADIUS):
    """True when `pos` is within `radius` (Chebyshev) of the enemy spawn region."""
    key = (pos.x, pos.y, radius)
    near = _near_base.get(key)
    if near is None:
        area = cambc.Bitboard()
        area.draw_chebyshev(pos, radius)
        near = _near_base[key] = not (area & game_map.spawn_region(Team.ENEMY)).is_empty()
    return near


_spawn_tiles = {}       # team -> list of spawn Vec2 (static)


def spawn_distance(pos, team):
    """Chebyshev distance from `pos` to the nearest spawn tile of `team`."""
    tiles = _spawn_tiles.get(team)
    if tiles is None:
        tiles = _spawn_tiles[team] = game_map.spawn_region(team).positions()
    return min(pos.chebyshev_distance(t) for t in tiles)


# ------------------------------------------------- packed CAPTURER / PLAN_SEQ byte

def get_capturer():
    """SQUAD index of the capturer, NONE (255) when unset."""
    v = MEM[CAPTURER_BYTE] & 7
    return NONE if v == 7 else v


def set_capturer(index):
    """index may be NONE."""
    mem = MEM
    mem[CAPTURER_BYTE] = (mem[CAPTURER_BYTE] & 0xF8) | (7 if index == NONE else index)


def get_plan_seq():
    return MEM[CAPTURER_BYTE] >> 3


def bump_plan_seq():
    """1..31, never 0 once started."""
    mem = MEM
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
    return bool(MEM[byte] & bit)


def set_away(value, index=None):
    """Read-modify-write of ONE AWAY bit."""
    index = my_index() if index is None else index
    if index == NONE or index >= len(SQUAD):
        return
    byte, bit = _away_slot(index)
    cur = MEM[byte]
    new = ((cur | bit) if value else (cur & ~bit)) & 0xFF
    if new != cur:
        MEM[byte] = new


# ------------------------------------------------------------ dash strike
# MILESTONES_BYTE bits 0-5 were a write-only "150g milestone" flag nobody read; they now hold the
# STRIKE target: 0 = no strike, else camp index + 1 (so camps 0..62 only; MAX_STRIKE_CAMPS).
# While a strike is out, every TRAVEL dasher is a striker (its plan is the strike target) and every
# other champion, including combat-dash tanks, stays with the main squad. away_mask() is VIEW-based:
# the main squad sees the strikers as away, the strikers see everyone else as away, so the squad
# maths (leader, ready ratio, power, present masks) work unchanged for either group.
DASH_IDX_MASK = 0x3F
MAX_STRIKE_CAMPS = 62
_dmask = (-1, 0)


def dasher_mask():
    """Bit i = SQUAD member i travel-dashes (static). Combat dashes stay with the main squad."""
    global _dmask
    if _dmask[0] != len(SQUAD):
        m = 0
        for i, name in enumerate(SQUAD):
            if roster.spec(name).travel_dash:
                m |= 1 << i
        _dmask = (len(SQUAD), m)
    return _dmask[1]


def strike_possible():
    """Mixed squad: at least one dasher and at least one champion that cannot dash."""
    m = dasher_mask()
    return m != 0 and m != full_mask()


def strike_active():
    return bool(MEM.buf[MILESTONES_BYTE] & DASH_IDX_MASK)


def get_dash_idx():
    v = MEM[MILESTONES_BYTE] & DASH_IDX_MASK
    return NONE if v == 0 else v - 1


def set_dash_idx(index):
    cur = MEM[MILESTONES_BYTE]
    new = (cur & 0xC0) | (0 if index == NONE else index + 1)
    if new != cur:
        MEM[MILESTONES_BYTE] = new


def other_group_mask():
    """Squad members of the OTHER group while a strike is out (0 when none): they are not 'away'
    in the sense of having left the fight, they simply play a different plan."""
    if not strike_active():
        return 0
    d = dasher_mask()
    return (full_mask() & ~d) if (_my_bit() & d) else d


def in_strike():
    """This champion is a dasher and a strike is out."""
    return strike_active() and bool(_my_bit() & dasher_mask())


def away_mask():
    """Bit i = squad index i is away (bits 0-5, like the other masks)."""
    # AWAY of index i: byte i // 2, bit 6 + i % 2 (see AWAY_BYTES), so every byte holds two.
    buf = MEM.buf
    mask = (((buf[DEAD_BYTE] >> 6) & 3) | (((buf[MILESTONES_BYTE] >> 6) & 3) << 2)
            | (((buf[UNSYNC_BYTE] >> 6) & 3) << 4))
    full = (1 << len(SQUAD)) - 1
    mask &= full
    if buf[MILESTONES_BYTE] & DASH_IDX_MASK:         # a dash strike is out: each group sees the other as away
        dashers = dasher_mask()
        mask |= (full & ~dashers) if (_my_bit() & dashers) else dashers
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
    return MEM[HUNT_ZONE_BYTE]


def set_zone(pos):
    MEM[HUNT_ZONE_BYTE] = zone_encode(pos)


def clear_zone():
    MEM[HUNT_ZONE_BYTE] = 0