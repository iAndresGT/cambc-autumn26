"""Binary codec for the draft lookup tables (fits the 1024 byte draft memory).

The draft encodes the tables with encode() and submits the bytes with
cambc.draft_memory.submit(). Gameplay bots call load() to get them back.

Only the raw information is stored; the priority scores of Lookup Table 1 are
recomputed by the decoder from the stored path distances, camp rewards and the
VALUE_PRIORITY / GOLD_PRIORITY constants used by the draft, so bots see exactly
the same matrix the draft built.

Layout (little endian):

    header   2s  magic b"LT"
             B   version
             B   flags            bit 0: distances are symmetric, only the
                                  upper triangle (i < j) is stored
             B   n_camps
             B   n_altars
             d   VALUE_PRIORITY
             d   GOLD_PRIORITY
             d   gold-only value  (value of a camp made only of gold clusters)
    camps    n_camps  * (H id, B x, B y, H health, H damage, H gems, H gold,
                         B gold_only)
    altars   n_altars * (B x, B y)               altar ids are 1..n_altars
    dists    one byte per entry, 255 = unreachable, otherwise min(dist, 254)

Node order (matrix rows and columns): S, camps in stored order, altars in
stored order. Labels are "S", "M<id>" and "A<id>".

Fuel: Python is expensive inside the sandbox (roughly 1e4 fuel per simple loop
iteration), so both directions avoid per-entry Python loops: the distance block
is moved as raw bytes and the decoder computes matrix entries only on demand.
"""

import math
import struct

MAGIC = b"LT"
VERSION = 2
MAX_SIZE = 1024
INF_BYTE = 255
MAX_DIST = 254
U16_MAX = 65535

_HEADER = struct.Struct("<2sBBBBddd")
_CAMP = struct.Struct("<HBBHHHHB")
_ALTAR = struct.Struct("<BB")

FLAG_SYMMETRIC = 1


def camp_priority(gems, gold, dist, value_priority, gold_priority,
                  gold_only=False, gold_only_value=0.0):
    """Priority score of a camp destination; 0.0 when unreachable.

    A gold-only camp (made only of gold clusters) has the fixed value
    gold_only_value instead of the gems/gold formula.
    """
    if dist == math.inf:
        return 0.0
    if gold_only:
        value = gold_only_value
    else:
        value = value_priority * (gems + gold_priority * gold)
    # Distinct nodes sharing a tile would give dist 0; avoid dividing by zero.
    return value / max(dist, 1)


def _u16(value):
    return max(0, min(U16_MAX, int(round(value))))


def _dist_byte(dist):
    if dist == math.inf:
        return INF_BYTE
    return max(0, min(MAX_DIST, int(dist)))


# ---------------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------------

def encode(nodes, distances, camp_stats, value_priority, gold_priority, symmetric=None,
           gold_only_value=0.0):
    """Encode the lookup tables as bytes.

    Args:
        nodes: node dicts in matrix order (S first, then camps, then altars).
               Camp nodes need "id", "gems", "gold" and optionally "gold_only"
               (value gold_only_value / dist); altar nodes need "coords".
        distances: square matrix of raw path distances. Entries are either
               math.inf / numbers, or already bytes values (0..254, 255 =
               unreachable), which is the cheap path.
        camp_stats: {camp id: {"coords", "health", "damage"}}.
        value_priority, gold_priority: constants used for the priority score.
        symmetric: True if distances[i][j] == distances[j][i] is guaranteed
               (skips the check); None to check.

    Raises ValueError if the result exceeds the 1024 byte draft memory.
    """
    size = len(nodes)
    if size == 0 or nodes[0]["type"] != "spawn":
        raise ValueError("first node must be the spawn")
    camps = [n for n in nodes if n["type"] == "camp"]
    altars = [n for n in nodes if n["type"] == "altar"]
    if len(camps) > 255 or len(altars) > 255 or size != 1 + len(camps) + len(altars):
        raise ValueError("bad node counts")
    # Order is guaranteed by the builder (spawn, camps, altars); check the ends only.
    if camps and nodes[1]["type"] != "camp" or altars and nodes[-1]["type"] != "altar":
        raise ValueError("nodes must be ordered: spawn, camps, altars")

    # Rows of the distance block that will be stored.
    if symmetric is None:
        symmetric = all(_dist_byte(distances[i][j]) == _dist_byte(distances[j][i])
                        for i in range(size) for j in range(i + 1, size))
    rows = []
    for i in range(size):
        row = distances[i][i + 1:] if symmetric else distances[i]
        try:
            rows.append(bytes(row))          # fast path: already 0..255 ints
        except (TypeError, ValueError):
            rows.append(bytes([_dist_byte(d) for d in row]))

    parts = [_HEADER.pack(MAGIC, VERSION, FLAG_SYMMETRIC if symmetric else 0,
                          len(camps), len(altars),
                          float(value_priority), float(gold_priority),
                          float(gold_only_value))]
    for node in camps:
        stats = camp_stats[node["id"]]
        x, y = stats["coords"]
        parts.append(_CAMP.pack(node["id"], x, y, _u16(stats["health"]), _u16(stats["damage"]),
                                _u16(node["gems"]), _u16(node["gold"]),
                                1 if node.get("gold_only") else 0))
    for node in altars:
        x, y = node["coords"]
        parts.append(_ALTAR.pack(x, y))
    parts.extend(rows)

    out = b"".join(parts)
    if len(out) > MAX_SIZE:
        raise ValueError("encoded lookup tables take %d bytes (max %d)" % (len(out), MAX_SIZE))
    return out


# ---------------------------------------------------------------------------
# Decoder
# ---------------------------------------------------------------------------

class LookupTables:
    """Decoded lookup tables. Matrix entries are computed on demand.

    nodes:       list of dicts {label, type, id, ...} in matrix order. Camp nodes
                 also have "coords", "gems", "gold"; altar nodes have "coords".
    camp_stats:  Lookup Table 2, {camp id: {id, coords, health, damage}}.
    matrix:      Lookup Table 1 (built lazily, in full, on first access).
                 matrix[i][j] is the priority score if node j is a camp, else
                 the path distance; math.inf when unreachable for non camp
                 destinations, 0.0 for unreachable camps and the diagonal.
    distances:   raw path distances (lazy; math.inf if unreachable, 0 diagonal).

    Prefer entry() / distance() / best_camps_from(), which only touch what they
    need.
    """

    def __init__(self, nodes, camp_stats, dist_block, symmetric,
                 value_priority, gold_priority, gold_only_value=0.0):
        self.nodes = nodes
        self.camp_stats = camp_stats
        self._dist = dist_block
        self._symmetric = symmetric
        self._vp = value_priority
        self._gp = gold_priority
        self._gov = gold_only_value
        self._size = len(nodes)
        self._index = {n["label"]: i for i, n in enumerate(nodes)}
        self._matrix = None
        self._distances = None

    # -- raw access by index -------------------------------------------------

    def dist_at(self, i, j):
        """Raw path distance between node indices (math.inf if unreachable)."""
        if i == j:
            return 0
        size = self._size
        if self._symmetric:
            if i > j:
                i, j = j, i
            pos = i * (size - 1) - i * (i - 1) // 2 + (j - i - 1)
        else:
            pos = i * size + j
        b = self._dist[pos]
        return math.inf if b == INF_BYTE else b

    def entry_at(self, i, j):
        """Lookup Table 1 value between node indices."""
        if i == j:
            return 0.0
        dist = self.dist_at(i, j)
        node = self.nodes[j]
        if node["type"] == "camp":
            return camp_priority(node["gems"], node["gold"], dist, self._vp, self._gp,
                                 node["gold_only"], self._gov)
        return dist

    # -- full tables (lazy) --------------------------------------------------

    @property
    def distances(self):
        if self._distances is None:
            n = self._size
            self._distances = [[self.dist_at(i, j) for j in range(n)] for i in range(n)]
        return self._distances

    @property
    def matrix(self):
        if self._matrix is None:
            n = self._size
            self._matrix = [[self.entry_at(i, j) for j in range(n)] for i in range(n)]
        return self._matrix

    # -- by label ------------------------------------------------------------

    def index(self, label):
        """Row/column index of a node label ("S", "M<id>", "A<id>")."""
        return self._index[label]

    def entry(self, src, dst):
        """matrix value between two labels."""
        return self.entry_at(self._index[src], self._index[dst])

    def distance(self, src, dst):
        """Raw path distance between two labels."""
        return self.dist_at(self._index[src], self._index[dst])

    def camp_labels(self):
        return [n["label"] for n in self.nodes if n["type"] == "camp"]

    def altar_labels(self):
        return [n["label"] for n in self.nodes if n["type"] == "altar"]

    def camp_scores(self, src, damage, health):
        """{camp label: score} for every camp except src (node -> camp).

        score = table1_value * (damage / camp_health - camp_damage / health)

        table1_value is matrix[src][camp] (the camp priority score), camp_health
        and camp_damage come from Lookup Table 2, and damage / health are the
        attacker's own damage and health. Camp health is always >= 1; health is
        clamped to a minimum of 1 to avoid dividing by zero.
        """
        i = self._index[src]
        health = max(health, 1)
        scores = {}
        for j, node in enumerate(self.nodes):
            if node["type"] != "camp" or j == i:
                continue
            stats = self.camp_stats[node["id"]]
            scores[node["label"]] = self.entry_at(i, j) * (
                damage / stats["health"] - stats["damage"] / health)
        return scores

    def best_camps_from(self, src, damage, health):
        """Camp labels from src ordered by descending camp_scores()."""
        scores = self.camp_scores(src, damage, health)
        # Ordenar de mayor a menor los positivos y de menor a mayor los negativos
        return sorted(scores, key=lambda k: (scores[k] < 0, -scores[k] if scores[k] >= 0 else scores[k]))

    def camp(self, label):
        """Statistics record of a camp node label."""
        return self.camp_stats[self.nodes[self._index[label]]["id"]]


def decode(data):
    """Decode bytes produced by encode(); raises ValueError if malformed.

    Trailing bytes after the distance block are ignored (the engine may pad
    the draft memory).
    """
    data = bytes(data)
    if len(data) < _HEADER.size:
        raise ValueError("lookup tables too short (%d bytes)" % len(data))
    magic, version, flags, n_camps, n_altars, value_priority, gold_priority, gold_only_value = \
        _HEADER.unpack_from(data, 0)
    if magic != MAGIC or version != VERSION:
        raise ValueError("not lookup tables (bad magic/version, %d bytes)" % len(data))
    pos = _HEADER.size

    nodes = [{"label": "S", "type": "spawn", "id": 0}]
    camp_stats = {}
    for _ in range(n_camps):
        cid, x, y, health, damage, gems, gold, gold_only = _CAMP.unpack_from(data, pos)
        pos += _CAMP.size
        nodes.append({"label": "M%d" % cid, "type": "camp", "id": cid,
                      "coords": (x, y), "gems": gems, "gold": gold,
                      "gold_only": bool(gold_only)})
        camp_stats[cid] = {"id": cid, "coords": (x, y), "health": health, "damage": damage}
    for n in range(1, n_altars + 1):
        x, y = _ALTAR.unpack_from(data, pos)
        pos += _ALTAR.size
        nodes.append({"label": "A%d" % n, "type": "altar", "id": n, "coords": (x, y)})

    size = len(nodes)
    symmetric = bool(flags & FLAG_SYMMETRIC)
    expected = size * (size - 1) // 2 if symmetric else size * size
    if len(data) - pos < expected:
        raise ValueError("lookup tables have wrong distance block size (%d bytes, need %d)"
                         % (len(data) - pos, expected))

    return LookupTables(nodes, camp_stats, data[pos:pos + expected], symmetric,
                        value_priority, gold_priority, gold_only_value)


_cached = None
_loaded = False


def load():
    """Lookup tables from the draft memory, or None if missing/invalid.

    Decoded once per bot instance and cached.
    """
    global _cached, _loaded
    if not _loaded:
        _loaded = True
        try:
            import cambc
            _cached = decode(bytes(cambc.draft_memory))
        except Exception as error:
            print("[lookup] could not decode draft memory:", repr(error), flush=True)
            _cached = None
    return _cached
