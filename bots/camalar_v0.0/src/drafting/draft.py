import sys

import cambc
from drafting import lookup_codec

# Native building blocks: map() over these runs whole rows without Python bytecode.
from operator import add, floordiv, itemgetter, mod, mul

PRIORITY = [
    cambc.ChampionDraft.RYTH,
    cambc.ChampionDraft.TAVI,
    cambc.ChampionDraft.VENDETTA,
    cambc.ChampionDraft.CASSI_AND_ISSAC,
    cambc.ChampionDraft.STELLAR
]

# Configuration of the priority score of camp destinations (Lookup Table 1).
GOLD_PRIORITY = 0.2
VALUE_PRIORITY = 2
# Camp groups made only of gold clusters have this fixed value in Lookup Table 1
# (score = GOLD_ONLY_VALUE / dist), instead of the gems/gold formula.
GOLD_ONLY_VALUE = 0.001
GOLD_CLUSTER = cambc.CampType.GOLD_CLUSTER

# Fuel left that the table building must never touch: the champion pick (and
# the memory submit) happen after it, and a draft that runs out of fuel without
# picking gets random champions.
FUEL_RESERVE = 3000000

# Filled in by play() so later code can reuse them.
NODES = []          # node metadata, same order as matrix rows/columns
CAMP_STATS = {}     # Lookup Table 2, keyed by camp group id
ENCODED = b""       # Encoded tables submitted as draft memory
_prepared = False

# Distances are stored as bytes straight away (see lookup_codec).
UNREACHABLE = lookup_codec.INF_BYTE
MAX_DIST = lookup_codec.MAX_DIST

_fuel_marks = []


def _mark(name):
    """Remember the fuel left at this point; logged once by prepare_lookup_tables."""
    _fuel_marks.append((name, cambc.fuel_remaining()))


def log(*args):
    # flush=True por si la salida se bufferiza y se pierde al terminar el turno
    print("[draft]", *args, flush=True)
    print("[draft-err]", *args, file=sys.stderr, flush=True)


# Fuel notes: Python is very expensive in the sandbox (thousands of fuel per
# simple loop iteration), so the code below keeps per-item Python work minimal:
# native Bitboard / DistanceField operations, map()/bytes()/min() over whole
# rows instead of loops over pairs, no per-entry matrix computation (the decoder
# rebuilds Lookup Table 1 on demand), no exceptions, no sorting with key functions.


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
    """(health, strength, gold_only) of a camp group, from the camp design stats.

    Camps are not visible during the draft, so live values are unavailable;
    design stats are cached per camp kind (`design`) to avoid repeated calls.

    health   = max(1, sum(health of members with strength > 0))
    strength = sum(strength of every member)
    gold_only = every member is a gold cluster
    """
    health = 0.0
    strength = 0.0
    gold_only = True
    for c in group.camps():
        kind = c.kind()
        if kind != GOLD_CLUSTER:
            gold_only = False
        stats = design.get(kind)
        if stats is None:
            base = c.base_stats()
            stats = design[kind] = (base.base_strength, base.base_health)
        strength += stats[0]
        if stats[0] > 0:
            health += stats[1]
    return max(1, health), strength, gold_only


# ---------------------------------------------------------------------------
# Distances
# ---------------------------------------------------------------------------
# DistanceField.export_linear_buffer() is a row-major memoryview with one u16
# per tile (index y * width + x): 0 at the roots, 65535 for unreached tiles.
# The BFS is capped at MAX_DIST, so anything above that is "unreachable".

def _bfs(impassable, roots, destinations, max_distance=MAX_DIST):
    """Distance buffer from `roots` around `impassable` tiles.

    The search stops once every tile of `destinations` is reached, or at
    `max_distance` steps (the other tiles are left unreached), which is much
    cheaper than flooding the map.

    Every node's tiles (spawn region, camp spawn tiles, altar access tiles) are
    walkable by construction, so `impassable` can be used as is.
    """
    if cambc.fuel_remaining() < FUEL_RESERVE:
        raise RuntimeError("draft out of fuel while building the lookup tables")
    field = cambc.DistanceField()
    field.compute_to(impassable, roots, destinations, cambc.Bitboard(), max_distance)
    return field.export_linear_buffer()


def _gather(buf, indexes):
    """Tuple of buf[i] for i in indexes, in one native call when possible."""
    if not indexes:
        return ()
    if len(indexes) == 1:                  # itemgetter(i) would return a scalar
        return (buf[indexes[0]],)
    return itemgetter(*indexes)(buf)


class _CampReader:
    """Reads, from a distance buffer, the distance to every camp as one bytes row."""

    def __init__(self, camp_nodes, width):
        tiles = [[p.y * width + p.x for p in n["tiles"].positions()] for n in camp_nodes]
        count = len(tiles)
        # Camps have 1..K tiles: pad every camp to K tiles, laid out in K blocks
        # of `count` indices (block k = k-th tile of every camp), so that the K
        # blocks zip into per-camp minimums natively.
        self.count = count
        blocks = max([len(t) for t in tiles]) if count else 0
        self.blocks = [[t[k] if k < len(t) else t[0] for t in tiles] for k in range(blocks)]
        self.cap = [UNREACHABLE] * count

    def read(self, buf, start=0):
        """Distances to camps start.. as bytes (65535 = unreached -> 255)."""
        if start >= self.count:
            return b""
        vals = [_gather(buf, block[start:]) for block in self.blocks]
        if len(vals) > 1:
            vals = map(min, *vals)
        else:
            vals = vals[0]
        return bytes(map(min, vals, self.cap))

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
        health, damage, gold_only = _camp_group_stats(group, design)
        nodes.append({"label": "M%d" % gid, "type": "camp", "id": gid,
                      "tiles": group.spawn_tiles(),
                      "gems": group.gem_value(), "gold": group.gold_value(),
                      "gold_only": gold_only})

        # Coordinates: first spawn tile of the group in row-major order.
        y, x = min([(c.spawn_position().y, c.spawn_position().x) for c in group.camps()])
        camp_stats[gid] = {"id": gid, "coords": (x, y), "health": health, "damage": damage}

    _mark("camps")

    # Altars: connected altar tiles form one node.
    for n, (coords, component) in enumerate(_altar_groups(gm), start=1):
        nodes.append({"label": "A%d" % n, "type": "altar", "id": n,
                      "coords": coords,
                      "tiles": _altar_access_tiles(component, impassable)})

    _mark("altars")

    camps = [n for n in nodes if n["type"] == "camp"]
    altars = [n for n in nodes if n["type"] == "altar"]
    profiles = {lookup_codec.profile_key(n, camp_stats[n["id"]]) for n in camps}
    encoding = lookup_codec.choose_encoding(len(camps), len(profiles), len(altars),
                                            sorted(camp_stats) != list(range(len(camps))))
    if encoding is None:
        raise ValueError("too many camps for the draft memory: %d camps, %d altars"
                         % (len(camps), len(altars)))

    width = gm.width()
    reader = _CampReader(camps, width)
    spawn_tiles = [p.y * width + p.x for p in spawn.positions()]

    # Path distances between tile sets are symmetric, so only the upper
    # triangle over S + camps is searched: row i = distances from node i to the
    # camps after it, from one BFS per source. Roots are at distance 0, so
    # overlapping tile sets give distance 0 on their own. Altars are not part of
    # the triangle: see the nearest-altar search below.
    # Each search only needs to reach its destinations: camps_from[k] = tiles of
    # camps k.. (built natively).
    camps_from = [cambc.Bitboard()]
    for node in reversed(camps):
        camps_from.insert(0, camps_from[0] | node["tiles"])

    rows = [reader.read(_bfs(impassable, spawn, camps_from[0]))]          # S -> camps
    for k, node in enumerate(camps):                                      # camp k -> later camps
        if k + 1 < len(camps):
            rows.append(reader.read(_bfs(impassable, node["tiles"], camps_from[k + 1]), k + 1))
        else:
            rows.append(b"")

    _mark("bfs")

    # Nearest altar of S and of every camp. One search per altar, run *from* the
    # altar and read at S and the camps. Each (distance, altar id) pair is packed
    # in one number, distance * 256 + id, so that min() keeps the nearest altar
    # (and its id) natively. A search can never improve a source farther away
    # than that source's current best, so it stops at the largest current best:
    # most searches, after the first, are cut short.
    count = len(camps) + 1
    shift = [256] * count
    best = [UNREACHABLE * 256] * count                                    # distance 255, no altar
    reach = camps_from[0] | spawn
    bound = MAX_DIST
    for i, node in enumerate(altars):
        buf = _bfs(impassable, node["tiles"], reach, bound)
        spawn_dist = min(min(_gather(buf, spawn_tiles)), UNREACHABLE)
        dists = bytes([spawn_dist]) + reader.read(buf)
        keys = map(add, map(mul, dists, shift), [i + 1] * count)
        best = list(map(min, best, keys))
        bound = min(MAX_DIST, max(best) // 256)
    nearest = list(zip(bytes(map(mod, best, shift)), bytes(map(floordiv, best, shift))))

    _mark("altars-nearest")
    _validate(nodes, camp_stats)
    return nodes, camp_stats, encoding, rows, nearest


def _validate(nodes, camp_stats):
    camp_ids = {n["id"] for n in nodes if n["type"] == "camp"}
    assert camp_ids == set(camp_stats), "camp nodes and stats records differ"
    assert all(s["health"] >= 1 for s in camp_stats.values())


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

    for champ in PRIORITY[:n]:
        if champ not in mine:
            cambc.draft.pick(champ)
            log("Elegido", cambc.ChampionDraft.to_string(champ))
            break


def prepare_lookup_tables():
    """Build + encode the lookup tables the first time it is called.

    Never raises: on any failure (too many camps for 1024 bytes, out of fuel...)
    the draft memory stays empty, the champions are still picked, and the bots
    fall back to their default targets.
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
