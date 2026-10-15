import sys

import cambc
from drafting import lookup_codec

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
# native Bitboard operations where possible, no per-entry matrix computation
# (the decoder rebuilds Lookup Table 1 on demand), no exceptions, no sorting
# with key functions.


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
    """(health, strength) of a camp group, from the camp design stats.

    Camps are not visible during the draft, so live values are unavailable;
    design stats are cached per camp kind (`design`) to avoid repeated calls.

    health   = max(1, sum(health of members with strength > 0))
    strength = sum(strength of every member)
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
# Lookup tables
# ---------------------------------------------------------------------------

def build_lookup_tables():
    """Build the raw data of both lookup tables.

    Returns (nodes, camp_stats, distances):
      nodes:       list of dicts {label, type, id, tiles}; index i is row i and
                   column i of Lookup Table 1. Camp nodes also have gems/gold
                   and altar nodes have coords.
      camp_stats:  Lookup Table 2, {group id: {id, coords, health, damage}},
                   one record per camp group, with the same id as the "M<id>"
                   node.
      distances:   square matrix of shortest path distances as byte values:
                   0 on the diagonal, UNREACHABLE (255) if there is no path
                   (or it is longer than 254 steps).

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

    size = len(nodes)
    distances = [[UNREACHABLE] * size for _ in range(size)]
    for i in range(size):
        distances[i][i] = 0

    # Path distances between tile sets are symmetric, so only the pairs i < j
    # are searched (one BFS per node except the last) and mirrored. The spawn
    # is node 0 and therefore only ever a source, never scanned as a
    # destination. Tile lists are extracted once, not once per pair. Roots are
    # at distance 0, so overlapping tile sets give distance 0 on their own.
    dst_tiles = [None] + [n["tiles"].positions() for n in nodes[1:]]
    for i in range(size - 1):
        roots = nodes[i]["tiles"]
        if roots.is_empty():
            continue  # stays unreachable
        field = cambc.DistanceField()
        visited = cambc.Bitboard()
        field.compute(impassable & ~roots, roots, visited, MAX_DIST)
        visited |= roots
        is_visited = visited.is_set
        get = field.get
        row_i = distances[i]
        for j in range(i + 1, size):
            best = UNREACHABLE
            for p in dst_tiles[j]:
                if is_visited(p):
                    d = get(p)
                    if d < best:
                        best = d
            row_i[j] = distances[j][i] = best

    _mark("bfs")
    _validate(nodes, camp_stats)
    return nodes, camp_stats, distances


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
    """Build + encode the lookup tables the first time it is called."""
    global NODES, CAMP_STATS, ENCODED, _prepared
    if _prepared:
        return
    _prepared = True
    fuel_start = cambc.fuel_remaining()
    try:
        NODES, CAMP_STATS, distances = build_lookup_tables()
        ENCODED = lookup_codec.encode(NODES, distances, CAMP_STATS,
                                      VALUE_PRIORITY, GOLD_PRIORITY, symmetric=True,
                                      gold_only_value=GOLD_ONLY_VALUE)
        _mark("encode")
        # A single print: printing also costs fuel.
        stages = []
        prev = fuel_start
        for name, left in _fuel_marks:
            stages.append((name, prev - left))
            prev = left
        log("Lookup tables:", len(NODES), "nodos,", len(ENCODED), "bytes. Fuel inicio",
            fuel_start, "por fase", stages)
    except Exception as e:
        log("Error construyendo lookup tables:", repr(e))
