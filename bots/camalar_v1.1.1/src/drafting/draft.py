import cambc
from drafting import lookup_codec

# Native building blocks: map() over these runs whole rows without Python bytecode.
from operator import itemgetter
from bots.helper import log
from bots.common import ROSTER
from bots import roster

# Draft order comes from the roster, so the two can never drift apart.
PRIORITY = [d for d, _ in ROSTER]

# Configuration of the priority score of camp destinations (Lookup Table 1).
GOLD_PRIORITY = 0.4
VALUE_PRIORITY = 1.5
GEM_CLUSTER_PRIORITY = 0.9
# Camp groups made only of gold clusters have this fixed value in Lookup Table 1
# (score = GOLD_ONLY_VALUE / dist), instead of the gems/gold formula.
GOLD_ONLY_VALUE = 0.001
GOLD_CLUSTER = cambc.CampType.GOLD_CLUSTER
GOLEM = cambc.CampType.GOLEM
MONOLITH = cambc.CampType.MONOLITH
BIG_HEALTH = 4500          # Golem 5k / Monolith 20k; elk is 2.4k

# Fuel left that the table building must never touch: the champion pick (and
# the memory submit) happen after it, and a draft that runs out of fuel without
# picking gets random champions.
FUEL_RESERVE = 3000000

# Use the map symmetry to skip searches whose result is the mirror image of one
# already done (False = search everything, as camalar_v0.0 does).
USE_SYMMETRY = True
# Log the encoded tables as hex (to compare two builds); costs fuel.
DUMP_TABLES = False

# Filled in by play() so later code can reuse them.
NODES = []          # node metadata, same order as matrix rows/columns
CAMP_STATS = {}     # Lookup Table 2, keyed by camp group id
ENCODED = b""       # Encoded tables submitted as draft memory
_prepared = False

# Distances are stored as bytes straight away (see lookup_codec).
UNREACHABLE = lookup_codec.INF_BYTE
MAX_DIST = lookup_codec.MAX_DIST

_fuel_marks = []
# One buffer reused by every _bfs() result (u16 per tile): a result is only valid
# until the next _bfs() call.
_row_buffer = None                          # allocated by the first _bfs()


def _mark(name):
    """Remember the fuel left at this point; logged once by prepare_lookup_tables."""
    _fuel_marks.append((name, cambc.fuel_remaining()))


# Fuel notes: Python is very expensive in the sandbox (thousands of fuel per
# simple loop iteration, ~1000 per call of a builtin such as min()), so the code
# below keeps per-item Python work minimal:
#   * native Bitboard / DistanceField operations;
#   * bytes slicing / map() / itemgetter over whole rows instead of loops;
#   * element-wise min() over rows done as integer arithmetic on all the
#     entries at once (see _lane_min), instead of one min() call per entry;
#   * one positions() call per camp, shared by everything that needs its tiles;
#   * no per-entry matrix computation (the decoder rebuilds Lookup Table 1 on
#     demand), no exceptions, no sorting with key functions.


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _altar_groups(gm):
    """Connected (8-neighbour) groups of altar tiles as (first tile (x, y), Bitboard).

    Groups are ordered by their first tile in row-major order (y, x), so the
    altar IDs (A1, A2, ...) are deterministic for a given map.

    The flood fill runs natively: reachable_tiles treats its board as walls, so
    on the inverted altar mask it walks through altar tiles only.
    """
    altars = gm.altars()
    not_altars = ~altars
    remaining = altars.copy()
    steps = gm.width() * gm.height()
    groups = []
    while not remaining.is_empty():
        origin = remaining.positions()[0]  # row-major: first tile of the group
        component = not_altars.reachable_tiles(origin, steps)
        component.set(origin)
        groups.append(((origin.x, origin.y), component))
        remaining &= ~component
    return groups


def _dilate(board):
    """Board grown by one tile in all 8 directions (native shifts)."""
    row = board | board.shift_right(1) | board.shift_right(-1)
    return row | row.shift_up(1) | row.shift_up(-1)


def _altar_access_tiles(altar_tiles, impassable):
    """Walkable tiles from which an altar can be used (Chebyshev distance 1)."""
    return _dilate(altar_tiles) & ~impassable


def _camp_group_stats(group, design):
    """(health, strength, gold_only, n_camps, big) of a camp group, from design stats.

    Camps are not visible during the draft, so live values are unavailable;
    design stats are cached per camp kind (`design`) to avoid repeated calls.

    health   = max(1, sum(health of members with strength > 0))
    strength = sum(strength of every member)
    gold_only = every member is a gold cluster
    n_camps  = members in the group (AoE / splash scoring)
    big      = group has a Golem or a Monolith
    """
    health = 0.0
    strength = 0.0
    gold_only = True
    n_camps = 0
    big = False
    for c in group.camps():
        n_camps += 1
        kind = c.kind()
        if kind != GOLD_CLUSTER:
            gold_only = False
        if kind == GOLEM or kind == MONOLITH:
            big = True
        stats = design.get(kind)
        if stats is None:
            base = c.base_stats()
            stats = design[kind] = (base.base_strength, base.base_health)
        strength += stats[0]
        if stats[0] > 0:
            health += stats[1]
        else:
            health += GEM_CLUSTER_PRIORITY * stats[1]
    return max(1, health), strength, gold_only, n_camps, big


def _tile_lists(boards, width):
    """For every board, its tiles as row-major indexes (y * width + x)."""
    return [[p.y * width + p.x for p in b.positions()] for b in boards]


# ---------------------------------------------------------------------------
# Map symmetry
# ---------------------------------------------------------------------------
# Mirrored nodes are the same distance apart: d(a, b) == d(a', b'). Mirror
# images are found from the tile lists (no extra native call per node).

def _mirror_flips():
    """(flip x, flip y) of the map symmetry, measured on a probe tile."""
    probe = cambc.Bitboard()
    probe.set(cambc.Vec2(0, 0))
    p = probe.reflect(cambc.game_map.symmetry()).positions()[0]
    return p.x != 0, p.y != 0


def _mirror_tile(index, width, height, flips):
    y, x = divmod(index, width)
    if flips[0]:
        x = width - 1 - x
    if flips[1]:
        y = height - 1 - y
    return y * width + x


def _is_involution(mirror):
    """Every node has a mirror, and the mirror of the mirror is the node itself."""
    return all([m >= 0 and mirror[m] == k for k, m in enumerate(mirror)])


def _mirror_camps(tiles, width, height, flips):
    """Index of the mirror image of every camp, or None if any camp has none.

    `tiles`: tile index list of every camp. A camp's mirror is the camp that owns
    the mirror image of its first tile (and has as many tiles).
    """
    owner = {}
    for k, ts in enumerate(tiles):
        owner.update(dict.fromkeys(ts, k))
    mirror = [owner.get(_mirror_tile(ts[0], width, height, flips), -1) for ts in tiles]
    if _is_involution(mirror) and all([len(tiles[m]) == len(ts) for m, ts in zip(mirror, tiles)]):
        return mirror
    return None


def _mirror_altars(altars, components, width, height, flips):
    """Index of the mirror image of every altar, or None if any altar has none."""
    mirror = []
    for node in altars:
        x, y = node["coords"]
        index = _mirror_tile(y * width + x, width, height, flips)
        point = cambc.Vec2(index % width, index // width)
        mirror.append(next((j for j, c in enumerate(components) if c.is_set(point)), -1))
    return mirror if _is_involution(mirror) else None


# ---------------------------------------------------------------------------
# Distances
# ---------------------------------------------------------------------------
# DistanceField.export_linear_buffer() is a row-major buffer with one u16 per
# tile (index y * width + x): 0 at the roots, 65535 for unreached tiles. The BFS
# is capped at MAX_DIST (< 255), so the LOW byte of every entry is the whole
# distance, and 255 (65535 & 255) means unreached. The buffer is kept as bytes
# and read at the low byte positions (2 * tile index), which avoids touching
# every tile.

def _bfs(impassable, roots, destinations, max_distance=MAX_DIST):
    """Distance buffer from `roots` around `impassable` tiles (u16 per tile).

    The buffer is shared: it is only valid until the next call.

    The search stops once every tile of `destinations` is reached, or at
    `max_distance` steps (the other tiles are left unreached), which is much
    cheaper than flooding the map.

    Every node's tiles (spawn region, camp spawn tiles, altar access tiles) are
    walkable by construction, so `impassable` can be used as is.
    """
    global _row_buffer
    if cambc.fuel_remaining() < FUEL_RESERVE:
        raise RuntimeError("draft out of fuel while building the lookup tables")
    field = cambc.DistanceField()
    field.compute_to(impassable, roots, destinations, cambc.Bitboard(), max_distance)
    if _row_buffer is None:
        _row_buffer = bytearray(cambc.DistanceField.linear_buffer_size())
    field.export_linear_buffer_into(_row_buffer)
    return _row_buffer


def _gather(buf, indexes):
    """Tuple of buf[i] for i in indexes, in one native call when possible."""
    if not indexes:
        return ()
    if len(indexes) == 1:                  # itemgetter(i) would return a scalar
        return (buf[indexes[0]],)
    return itemgetter(*indexes)(buf)


# Integer "lanes": a bytes row is turned into one big integer with a 16 (or 32)
# bit lane per entry, so that the same arithmetic runs on every entry at once.

def _lane_min(a, b, ones, high):
    """Entry-wise min of two integers with one 16-bit lane (value < 256) per entry.

    ones / high: 1 / 256 in every lane.

    (a | 256) - b has bit 8 set in a lane exactly when a >= b in that lane, and
    no lane borrows from its neighbour.
    """
    ge = (((a | high) - b) >> 8) & ones               # 1 where a >= b
    return a ^ ((a ^ b) & (ge * 255))


class _CampReader:
    """Reads, from a distance buffer (`_bfs` result), the distance to every camp.

    The camps are given as a list of tile index lists; read() returns one byte
    per camp: its distance to the nearest tile of the camp (255 = unreached).
    """

    def __init__(self, tile_lists):
        count = len(tile_lists)
        # Camps have 1..K tiles: pad every camp to K tiles, laid out in K blocks
        # of `count` indices (block k = k-th tile of every camp). One gather reads
        # every tile of every camp, and the K blocks then fold into per-camp
        # minimums. The indexes point at the low byte of the tile's u16
        # (2 * tile index).
        self.count = count
        self.blocks = max([len(t) for t in tile_lists]) if count else 0
        flat = [2 * (t[k] if k < len(t) else t[0]) for k in range(self.blocks) for t in tile_lists]
        # itemgetter of one index returns a scalar: ask for it twice
        self._gather = itemgetter(*(flat if len(flat) > 1 else flat * 2)) if flat else None
        self._ones = int.from_bytes(b"\x01\x00" * count, "little")     # 1 in every 16-bit lane
        self._high = self._ones << 8                                   # 256 in every lane
        self._mask = (1 << (16 * count)) - 1                           # the lanes of one block

    def read(self, buf, start=0):
        """Distances to the camps start.. as bytes."""
        count = self.count
        if start >= count:
            return b""
        wide = bytearray(2 * count * self.blocks)
        wide[0::2] = bytes(self._gather(buf))[:count * self.blocks]
        big = int.from_bytes(wide, "little")
        acc = big & self._mask
        shift = 16 * count
        for k in range(1, self.blocks):
            acc = _lane_min(acc, (big >> (shift * k)) & self._mask, self._ones, self._high)
        return acc.to_bytes(2 * count, "little")[start * 2::2]


def _lane_min32(a, b, ones, high):
    """Entry-wise min of two integers with one 32-bit lane (value < 65536) per entry."""
    gt = ((((a | high) - b - ones) >> 16)) & ones     # 1 where a > b
    return a ^ ((a ^ b) & (gt * 0xFFFF))


def _altar_keys(dist, altar_id):
    """32-bit lanes of key = distance * 256 + altar id, for every entry of `dist`."""
    wide = bytearray(4 * len(dist))
    wide[1::4] = dist
    wide[0::4] = bytes([altar_id]) * len(dist)
    return int.from_bytes(wide, "little")


# ---------------------------------------------------------------------------
# Lookup tables
# ---------------------------------------------------------------------------

def build_lookup_tables():
    """Build the raw data of both lookup tables.

    Returns (nodes, camp_stats, encoding, rows, nearest):
      nodes:       list of dicts {label, type, id, tiles}; index i is row i and
                   column i of Lookup Table 1. Camp nodes also have gems/gold/
                   gold_only and altar nodes have coords.
      camp_stats:  Lookup Table 2, {group id: {id, coords, health, damage}},
                   one record per camp group, with the same id as the "M<id>"
                   node.
      encoding, rows, nearest: the distances, in the form lookup_codec.encode()
                   takes. rows: upper triangle over S + camps, one bytes row
                   per node (255 = no path or longer than 254 steps).
                   nearest: (altar id, distance) of the nearest altar of S and
                   of every camp. No other altar distance is computed.

    Lookup Table 1 itself (priority scores for camp destinations, distances
    otherwise) is derived from these by lookup_codec: use
    lookup_codec.decode(ENCODED).matrix.
    """
    gm = cambc.game_map
    _mark("start")

    # Tiles that can never be walked through.
    impassable = (gm.walls() | gm.holes() | gm.altars()
                  | gm.spawn_region(cambc.Team.ENEMY))

    nodes = []

    # Spawn
    spawn = gm.spawn_region(cambc.Team.ALLY)
    nodes.append({"label": "S", "type": "spawn", "id": 0, "tiles": spawn})

    # Camp groups: one node and one stats record per group. The group's engine
    # handle, int(group), is its stable id (identical in both tables).
    camp_stats = {}
    design = {}
    for group in gm.camp_groups():
        gid = int(group)
        health, damage, gold_only, n_camps, big = _camp_group_stats(group, design)
        nodes.append({"label": "M%d" % gid, "type": "camp", "id": gid,
                      "tiles": group.spawn_tiles(),
                      "gems": group.gem_value(), "gold": group.gold_value(),
                      "gold_only": gold_only, "n_camps": n_camps, "big": big})
        camp_stats[gid] = {"id": gid, "coords": None, "health": health, "damage": damage}

    _mark("camps")

    # Altars: connected altar tiles form one node.
    components = []                        # the altar tiles themselves (for the mirror matching)
    for n, (coords, component) in enumerate(_altar_groups(gm), start=1):
        components.append(component)
        nodes.append({"label": "A%d" % n, "type": "altar", "id": n,
                      "coords": coords,
                      "tiles": _altar_access_tiles(component, impassable)})

    _mark("altars")

    camps = [n for n in nodes if n["type"] == "camp"]
    altars = [n for n in nodes if n["type"] == "altar"]
    width, height = gm.width(), gm.height()
    n = len(camps)

    # Tiles of every camp (row-major, so the first one is the camp's coordinates).
    tiles = _tile_lists([c["tiles"] for c in camps], width)
    for node, ts in zip(camps, tiles):
        camp_stats[node["id"]]["coords"] = (ts[0] % width, ts[0] // width)

    # Encoding that fits the draft memory. The profile of every camp is computed
    # once and kept in its node for the encoder.
    for node in camps:
        node["profile"] = lookup_codec.profile_key(node, camp_stats[node["id"]])
    encoding = lookup_codec.choose_encoding(len(camps), len({c["profile"] for c in camps}),
                                            len(altars),
                                            sorted(camp_stats) != list(range(len(camps))))
    if encoding is None:
        raise ValueError("too many camps for the draft memory: %d camps, %d altars"
                         % (len(camps), len(altars)))

    # Map symmetry: every camp (and altar) normally has a mirror image on the
    # map, and mirrored node pairs are the same distance apart:
    #     d(a, b) == d(a', b')        d(altar, camp) == d(altar', camp')
    # so a search from one camp of a mirror pair also gives the other's.
    # `slots` lays the camps out as [m0, m0', m1, m1', ...] (a camp that is its
    # own mirror takes two slots too); without usable symmetry it is the plain
    # camp order, searched one by one.
    _mark("tiles")
    flips = _mirror_flips() if USE_SYMMETRY and n else None
    mirror = _mirror_camps(tiles, width, height, flips) if flips else None
    _mark("mirror")
    if mirror is None:
        order = list(range(n))
        slot_of = order
    else:
        order, slot_of = [], [0] * n
        placed = [False] * n
        for k in range(n):
            if not placed[k]:
                m = mirror[k]
                placed[k] = placed[m] = True
                slot_of[k] = len(order)
                order += (k, m)
                if m != k:
                    slot_of[m] = len(order) - 1
    slots = len(order)
    slot_nodes = [camps[k] for k in order]
    reader = _CampReader([tiles[k] for k in order])   # reads distances in slot order
    slots_from = [cambc.Bitboard()]                   # slots_from[s] = tiles of slots s..
    for node in reversed(slot_nodes):
        slots_from.insert(0, slots_from[0] | node["tiles"])

    # S -> camps, and S -> every altar (so altars never need to be searched
    # towards S). Roots are at distance 0, so overlapping tile sets give
    # distance 0 on their own.
    _mark("slots")
    altar_tiles = _tile_lists([a["tiles"] for a in altars], width)
    reach_altars = cambc.Bitboard()
    for a in altars:
        reach_altars |= a["tiles"]
    row = _bfs(impassable, spawn, slots_from[0] | reach_altars)
    s_row = reader.read(row)
    s_altars = bytes([min(_gather(row, [2 * i for i in t]), default=UNREACHABLE)
                      for t in altar_tiles])

    _mark("S")
    # Camp -> camp distances, upper triangle only: row i holds the distances from
    # camp i to the camps after it (camp order).
    if mirror is None:
        tri = [reader.read(_bfs(impassable, node["tiles"], slots_from[k + 1]), k + 1)
               if k + 1 < n else b"" for k, node in enumerate(camps)]
    else:
        # One search per mirror pair (from its first camp), read at the slots that
        # are not covered yet. With A = d(m_t, m_u) = d(m_t', m_u') and
        # B = d(m_t, m_u') = d(m_t', m_u) for every pair of pairs t, u, the
        # search of pair t gives (A, B) for every u >= t, and (A, B) of u < t come
        # from the earlier searches (the matrix is symmetric). The rows of the
        # whole slot matrix are built with slices and swaps (all native).
        searched = []                         # searched[t]: row of pair t, zero padded
        matrix = []                           # matrix[s]: distances from slot s to all slots
        for t in range(slots // 2):
            part = reader.read(_bfs(impassable, slot_nodes[2 * t]["tiles"],
                                    slots_from[2 * t]), 2 * t)
            a_col = bytes(map(itemgetter(2 * t), searched))        # d(m_u, m_t), u < t
            b_col = bytes(map(itemgetter(2 * t + 1), searched))    # d(m_u, m_t'), u < t
            merged = bytearray(slots)
            merged[0::2] = a_col + part[0::2]
            merged[1::2] = b_col + part[1::2]
            matrix.append(bytes(merged))                           # row of m_t
            merged[0::2], merged[1::2] = merged[1::2], merged[0::2]
            matrix.append(bytes(merged))                           # row of m_t'
            searched.append(bytes(2 * t) + part)
        _mark("pairs")
        tri = [bytes(_gather(matrix[slot_of[i]], slot_of[i + 1:])) for i in range(n)]
    rows = [bytes(_gather(s_row, slot_of))] + tri

    _mark("bfs")

    # Nearest altar of S and of every camp. One search per altar (per mirror pair
    # of altars), run *from* the altar and read at the camps. Each (distance,
    # altar id) pair is packed in one number, distance * 256 + id, so that the
    # entry-wise min keeps the nearest altar (and its id) natively. A search can
    # never improve a camp farther away than its current best, so it stops at
    # the largest current best: most searches, after the first, are cut short.
    none = UNREACHABLE * 256                                      # distance 255, no altar
    best_s = min(min([s * 256 + a for a, s in enumerate(s_altars, 1)], default=none), none)
    ones = int.from_bytes(b"\x01\x00\x00\x00" * slots, "little")
    high = ones << 16
    best = int.from_bytes(b"\x00\xff\x00\x00" * slots, "little")  # key 255 * 256 in every lane
    altar_mirror = _mirror_altars(altars, components, width, height, flips) if mirror else None
    done = [False] * len(altars)
    bound = MAX_DIST
    for i, node in enumerate(altars):
        if done[i]:
            continue
        j = i if altar_mirror is None else altar_mirror[i]
        done[i] = done[j] = True
        w = reader.read(_bfs(impassable, node["tiles"], slots_from[0], bound))
        best = _lane_min32(best, _altar_keys(w, i + 1), ones, high)
        if j != i:                       # the mirrored altar sees every camp's mirror
            swapped = bytearray(slots)
            swapped[0::2], swapped[1::2] = w[1::2], w[0::2]
            best = _lane_min32(best, _altar_keys(swapped, j + 1), ones, high)
        bound = min(MAX_DIST, max(best.to_bytes(4 * slots, "little")[1::4], default=UNREACHABLE))
    out = best.to_bytes(4 * slots, "little")
    nearest = list(zip(bytes([best_s & 255]) + bytes(_gather(out[0::4], slot_of)),
                       bytes([best_s >> 8]) + bytes(_gather(out[1::4], slot_of))))

    _mark("altars-nearest")
    _validate(nodes, camp_stats)
    return nodes, camp_stats, encoding, rows, nearest


def _validate(nodes, camp_stats):
    camp_ids = {n["id"] for n in nodes if n["type"] == "camp"}
    assert camp_ids == set(camp_stats), "camp nodes and stats records differ"
    assert all(s["health"] >= 1 for s in camp_stats.values())


_features = None


def _features_from_tables(nodes, camp_stats, rows):
    """Map tag weights from the lookup tables already built (no extra map walk)."""
    camps = [n for n in nodes if n["type"] == "camp"]
    total = max(len(camps), 1)
    multi = big = monolith = 0
    gems = gold_amt = gold_only_amt = 0
    for node in camps:
        if node.get("n_camps", 1) > 1:
            multi += 1
        stats = camp_stats.get(node["id"]) or {}
        hp = stats.get("health", 0)
        if node.get("big") or hp >= BIG_HEALTH:
            big += 1
        if hp >= 15000:
            monolith += 1
        gems += node.get("gems", 0) or 0
        gold = node.get("gold", 0) or 0
        gold_amt += gold
        if node.get("gold_only"):
            gold_only_amt += gold
    loot = max(gems + gold_amt, 1)
    # Vesper's bonus is on gold *camps*, not on a Monolith that also happens to drop gold.
    gold_frac = gold_only_amt / loot
    gem_frac = gems / loot
    unreachable = 0
    if rows:
        unreachable = sum(1 for d in rows[0] if d == UNREACHABLE)
    stun = 2.2 * big / total
    shield = 2.2 * big / total
    tank = 1.0 * big / total
    heal = 1.4 * big / total
    if monolith:
        stun += 1.3
        shield += 1.5
        tank += 1.0
        heal += 0.7
    # Weights are 0..~2.5 (plus a monolith bump) so they swap the 3rd–5th pick, not Cassi.
    return {
        "aoe": 2.4 * multi / total,
        "stun": stun,
        "shield": shield,
        "heal": heal,
        "gold": 2.8 * gold_frac,
        "gem": 2.2 * gem_frac,
        "tank": tank,
        "burst": 0.5,
        "melee": 0.3 * multi / total,
        "unreachable": unreachable / total,
        "altars": sum(1 for n in nodes if n["type"] == "altar"),
        "multi": multi / total,
        "big": big / total,
    }


def _map_features():
    """{tag: weight}: what the map rewards (see roster.choose_pick). Cached, never raises."""
    global _features
    if _features is None:
        _features = {}
        try:
            if NODES and CAMP_STATS:
                _features = _features_from_tables(NODES, CAMP_STATS, None)
            else:
                groups = cambc.game_map.camp_groups()
                total = max(len(groups), 1)
                multi = big = monolith = gems = gold_amt = gold_only_amt = 0
                for g in groups:
                    camps = g.camps()
                    if len(camps) > 1:
                        multi += 1
                    kinds = [c.kind() for c in camps]
                    if GOLEM in kinds or MONOLITH in kinds:
                        big += 1
                    if MONOLITH in kinds:
                        monolith += 1
                    gv, ge = g.gold_value(), g.gem_value()
                    gold_amt += gv
                    gems += ge
                    if kinds and all(k == GOLD_CLUSTER for k in kinds):
                        gold_only_amt += gv
                loot = max(gems + gold_amt, 1)
                stun = 2.2 * big / total
                shield = 2.2 * big / total
                tank = 1.0 * big / total
                heal = 1.4 * big / total
                if monolith:
                    stun += 1.3
                    shield += 1.5
                    tank += 1.0
                    heal += 0.7
                _features = {"aoe": 2.4 * multi / total, "stun": stun,
                             "shield": shield, "heal": heal,
                             "gold": 2.8 * (gold_only_amt / loot),
                             "gem": 2.2 * (gems / loot),
                             "tank": tank, "burst": 0.5}
        except Exception as error:
            log("map features failed", repr(error))
    return _features


def play():
    #Choose the desired champs
    n = cambc.draft.team_size()
    mine = cambc.draft.current_draft(cambc.Team.ALLY)

    # Build and encode the lookup tables once, then (re)submit them as the
    # draft memory (copied to every champion). Bots read them back with
    # drafting.lookup_codec.load().
    # The submit MUST come before the pick: after cambc.draft.pick() the turn
    # is over for memory access ("requires the owning team's input boundary").
    prepare_lookup_tables()
    if ENCODED:
        cambc.draft_memory.submit(ENCODED)

    try:
        enemy = list(cambc.draft.current_draft(cambc.Team.ENEMY))
    except Exception:
        enemy = []
    champ = roster.choose_pick(mine, enemy, n, _map_features())
    if champ is not None:
        cambc.draft.pick(champ)
        log("Elegido", cambc.ChampionDraft.to_string(champ))


def prepare_lookup_tables():
    """Build + encode the lookup tables the first time it is called.

    Never raises: on any failure (too many camps for 1024 bytes, out of fuel...)
    the draft memory stays empty, the champions are still picked, and the bots
    fall back to their default targets.
    """
    global NODES, CAMP_STATS, ENCODED, _prepared, _features
    if _prepared:
        return
    _prepared = True
    fuel_start = cambc.fuel_remaining()
    try:
        NODES, CAMP_STATS, encoding, rows, nearest = build_lookup_tables()
        ENCODED = lookup_codec.encode(NODES, CAMP_STATS, encoding, rows, nearest,
                                      VALUE_PRIORITY, GOLD_PRIORITY, GOLD_ONLY_VALUE)
        _features = _features_from_tables(NODES, CAMP_STATS, rows)
        _mark("encode")
        if DUMP_TABLES:
            log("TABLES", ENCODED.hex())
        # A single print: printing also costs fuel.
        log("Lookup tables:", len(NODES), "nodos, codificacion", encoding, ",", len(ENCODED),
            "bytes.", _fuel_report(fuel_start))
    except Exception as e:
        ENCODED = b""
        log("Error construyendo lookup tables:", repr(e), _fuel_report(fuel_start))


def _fuel_report(fuel_start):
    stages = []
    prev = fuel_start
    for name, left in _fuel_marks:
        stages.append((name, prev - left))
        prev = left
    return "Fuel inicio %d por fase %s" % (fuel_start, stages)
