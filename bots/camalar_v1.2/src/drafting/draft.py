import cambc
from drafting import lookup_codec

# Native building blocks: map() over these runs whole rows without Python bytecode.
from operator import itemgetter
from bots import roster
from bots import dashmap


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
FUEL_RESERVE = 600000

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
# NIBBLE stores every distance >= 39 as the same code (45), so the pair searches can stop at 39
# steps. Unreached-but-reachable entries become 254 (-> that code); truly unreachable stay 255.
NIBBLE_CAP = 39
_CAP_TABLE = bytes(range(255)) + b"\xfe"
_ALTAR_ID = bytes([1]) * 255 + b"\x00"       # reachable -> altar id 1, 255 -> 0
MAX_DIST = lookup_codec.MAX_DIST

_fuel_marks = []


def log(*args):
    """Draft logger (no import of the gameplay stack, which costs fuel)."""
    print("[DRAFT]", *args, flush=True)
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



# ---------------------------------------------------------------------------
# Distances
# ---------------------------------------------------------------------------
# DistanceField.export_linear_buffer() is a row-major buffer with one u16 per
# tile (index y * width + x): 0 at the roots, 65535 for unreached tiles. The BFS
# is capped at MAX_DIST (< 255), so the LOW byte of every entry is the whole
# distance, and 255 (65535 & 255) means unreached. The buffer is kept as bytes
# and read at the low byte positions (2 * tile index), which avoids touching
# every tile.

def _uncap(part, start, dead):
    """Capped search result -> distances: 255 (not reached within the cap) becomes 254 except on
    the slots no search can ever reach (`dead`)."""
    out = bytearray(part.translate(_CAP_TABLE))
    for s in dead:
        if s >= start:
            out[s - start] = UNREACHABLE
    return out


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
    composition = {}
    values = []                     # loot value per camp (gems + 0.35 gold), for the island share
    for group in gm.camp_groups():
        gid = int(group)
        gems = group.gem_value()
        gold = group.gold_value()
        # (gems, gold, monsters) identifies the composition of a group (checked for up to 8
        # monsters: no two compositions share it), so each distinct group is inspected once:
        # group.camps() / kind() cost far more fuel than a dict lookup.
        n_camps = len(group)
        key = (gems, gold, n_camps)
        stats = composition.get(key) if n_camps <= 8 else None
        if stats is None:
            stats = _camp_group_stats(group, design)
            if n_camps <= 8:
                composition[key] = stats
        health, damage, gold_only, n_camps, big = stats
        nodes.append({"label": "M%d" % gid, "type": "camp", "id": gid,
                      "tiles": group.spawn_tiles(),
                      "gems": gems, "gold": gold,
                      "gold_only": gold_only, "n_camps": n_camps, "big": big})
        camp_stats[gid] = {"id": gid, "coords": None, "health": health, "damage": damage}
        values.append(gems + 0.35 * gold)

    _mark("camps")

    # Altars: ONE node for all of them. The bots only ever walk to any tile next to any altar,
    # so which altar is nearest never matters, and a single search from every altar tile at once
    # replaces one search per altar (see the nearest-altar stage).
    altar_mask = gm.altars()
    if not altar_mask.is_empty():
        first = altar_mask.positions()[0]
        nodes.append({"label": "A1", "type": "altar", "id": 1, "coords": (first.x, first.y),
                      "tiles": _altar_access_tiles(altar_mask, impassable)})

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
    row = _bfs(impassable, spawn, slots_from[0])
    s_row = reader.read(row)

    # Islands: camps walking cannot reach but a dash over a one-tile hole can. When there are any,
    # EVERY search below runs in the dash graph (bridge holes passable), so island distances need
    # no patching and the searches can stop early (see `dead`).
    graph = impassable
    global _island_frac, _island_count
    if s_row.count(UNREACHABLE):
        bridges = dashmap.bridge_holes()
        if not bridges.is_empty():
            graph = impassable & ~bridges
            s_dash = reader.read(_bfs(graph, spawn, slots_from[0]))
            walk = bytes(_gather(s_row, slot_of))
            dash = bytes(_gather(s_dash, slot_of))
            islands = [w == UNREACHABLE and d != UNREACHABLE for w, d in zip(walk, dash)]
            for node, flag in zip(camps, islands):
                node["island"] = flag
            if True in islands:
                _island_count = islands.count(True)
                _island_frac = sum([v for v, i in zip(values, islands) if i]) / max(sum(values), 1e-9)
            s_row = s_dash

    # Camps no search can reach (walled in, or on the enemy side): out of every destination set,
    # otherwise no search could ever "reach all destinations" and each one would flood the map.
    dead = ()
    if s_row.count(UNREACHABLE):
        dead = [s for s in range(slots) if s_row[s] == UNREACHABLE]
        slots_from = [cambc.Bitboard()]
        for s in range(slots - 1, -1, -1):
            slots_from.insert(0, slots_from[0] | slot_nodes[s]["tiles"]
                              if s_row[s] != UNREACHABLE else slots_from[0])

    _mark("S")
    cap = NIBBLE_CAP if encoding == lookup_codec.ENC_NIBBLE else MAX_DIST
    # Camp -> camp distances, upper triangle only: row i holds the distances from
    # camp i to the camps after it (camp order).
    if mirror is None:
        tri = []
        for k, node in enumerate(camps):
            if k + 1 >= n or s_row[k] == UNREACHABLE or slots_from[k + 1].is_empty():
                tri.append(bytes([UNREACHABLE]) * max(n - k - 1, 0))
                continue
            part = reader.read(_bfs(graph, node["tiles"], slots_from[k + 1], cap), k + 1)
            tri.append(_uncap(part, k + 1, dead) if cap < MAX_DIST else part)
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
            if ((s_row[2 * t] == UNREACHABLE and s_row[2 * t + 1] == UNREACHABLE)
                    or slots_from[2 * t].is_empty()):
                part = bytes([UNREACHABLE]) * (slots - 2 * t)     # nothing to search from / to
            else:
                part = reader.read(_bfs(graph, slot_nodes[2 * t]["tiles"],
                                        slots_from[2 * t], cap), 2 * t)
                if cap < MAX_DIST:
                    part = _uncap(part, 2 * t, dead)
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
    # Nearest altar of S and of every camp: ONE search from every altar tile at once, read at the
    # camps and at the spawn tiles (altars are a single node: the id is only a label).
    if altars:
        buf = _bfs(graph, altars[0]["tiles"], slots_from[0] | spawn)
        w = bytes(_gather(reader.read(buf), slot_of))
        spawn_idx = _tile_lists([spawn], width)[0]
        d_s = min(_gather(buf, [2 * i for i in spawn_idx]), default=UNREACHABLE)
    else:
        w = bytes([UNREACHABLE]) * n
        d_s = UNREACHABLE
    ids = w.translate(_ALTAR_ID)
    nearest = list(zip(bytes([0 if d_s == UNREACHABLE else 1]) + ids, bytes([d_s]) + w))

    _mark("altars-nearest")
    return nodes, camp_stats, encoding, rows, nearest


_island_frac = 0.0         # share of the map's loot on dash-only islands
_island_count = 0
_plan = None               # the roster plan, chosen once


def play():
    n = cambc.draft.team_size()
    mine = cambc.draft.current_draft(cambc.Team.ALLY)

    # Build and encode the lookup tables once, then (re)submit them as the draft memory.
    # The submit MUST come before the pick: after cambc.draft.pick() the turn is over for
    # memory access.
    prepare_lookup_tables()
    if ENCODED:
        cambc.draft_memory.submit(ENCODED)

    global _plan
    if _plan is None:                  # fixed plan, chosen once: many dash-only islands -> plan B
        _plan = roster.plan_for(_island_frac)
        log("Plan", "B (dash)" if _plan is roster.PLAN_B else "A", "island loot share %.2f, islands %d"
            % (_island_frac, _island_count))
    champ = roster.choose_pick(mine, n, _plan)
    if champ is not None:
        cambc.draft.pick(champ)
        log("Elegido", cambc.ChampionDraft.to_string(champ))


def prepare_lookup_tables():
    """Build + encode the lookup tables the first time it is called.

    Never raises: on any failure the draft memory stays empty, the champions are still picked
    (plan A) and the bots fall back to their default targets.
    """
    global NODES, CAMP_STATS, ENCODED, _prepared
    if _prepared:
        return
    _prepared = True
    fuel_start = cambc.fuel_remaining()
    try:
        NODES, CAMP_STATS, encoding, rows, nearest = build_lookup_tables()
        ENCODED = lookup_codec.encode(NODES, CAMP_STATS, encoding, rows, nearest,
                                      VALUE_PRIORITY, GOLD_PRIORITY, GOLD_ONLY_VALUE)
        _mark("encode")
        if DUMP_TABLES:
            log("TABLES", ENCODED.hex())
        log("Lookup tables:", len(NODES), "nodos, codificacion", encoding, ",", len(ENCODED),
            "bytes.", "islands", _island_count, _fuel_report(fuel_start))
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