"""Binary codec for the draft lookup tables (fits the 1024 byte draft memory).

The draft encodes the tables with encode() and submits the bytes with
cambc.draft_memory.submit(). Gameplay bots call load() to get them back.

Only the raw information is stored; the priority scores of Lookup Table 1 are
recomputed by the decoder from the stored path distances, camp rewards and the
VALUE_PRIORITY / GOLD_PRIORITY constants used by the draft, so bots see exactly
the same matrix the draft built.

Node order (matrix rows and columns): S, camps in stored order, altars in
stored order. Labels are "S", "M<id>" and "A<id>".

What is stored (everything else reads as math.inf, "not stored"):

  * the path distance between every pair of nodes among S and the camps
    (upper triangle only, the table is symmetric);
  * for S and for every camp, its NEAREST altar and the distance to it.
    There are no other altar distances (no altar-altar, and no camp-altar or
    spawn-altar pairs except the nearest one).

Layout (little endian):

    header    2s magic b"LT"
              B  version
              B  flags        bit 0 NIBBLE, bit 1 EXPLICIT_IDS
              B  n_camps
              B  n_altars
              B  n_profiles
              d  VALUE_PRIORITY
              d  GOLD_PRIORITY
              d  gold-only value  (value of a camp made only of gold clusters)
    profiles  n_profiles * (H health, H damage, H gems, H gold, B gold_only)
              Distinct camp statistics; camps point to them (many camps share one).
    camps     n_camps * ([H id,] B x, B y, B profile)
              The id is only stored with EXPLICIT_IDS; otherwise camp k has id k.
    altars    n_altars * (B x, B y)                altar ids are 1..n_altars
    dists     upper triangle over S + camps, row by row (i < j). One byte per
              entry (255 = unreachable, otherwise min(dist, 254)), or with
              NIBBLE 4 bits per entry, two per byte (first entry in the high
              nibble): a quantised distance, see NIBBLE_VALUES (15 = unreachable,
              max 45). Scores are then approximate. Exact is used when it fits
              in 1024 bytes, NIBBLE otherwise (see choose_encoding()).
    nearest   (n_camps + 1) * (B altar id, B distance): S first, then the camps.
              Exact distance byte; altar id 0 / distance 255 = no altar reachable.
    islands   ceil(n_camps / 8) bytes, bit k = camp k is an ISLAND: not reachable by
              walking, only by dashing over one-tile holes (see bots/dashmap.py). Table 3.
              The distances of island pairs in `dists` / S row are dash-graph distances
              (crossing a bridge hole costs one step), patched in by the draft.
    profile gold_only byte: bit 0 gold_only, bits 1-4 = (monsters in the group - 1).

Fuel: Python is expensive inside the sandbox (roughly 1e4 fuel per simple loop
iteration), so both directions avoid per-entry Python loops: the distance block
is moved as raw bytes and the decoder computes matrix entries only on demand.
"""

import math
import struct
#from bots.common import log

MAGIC = b"LT"
VERSION = 5
MAX_SIZE = 1024
INF_BYTE = 255
MAX_DIST = 254
U16_MAX = 65535

_HEADER = struct.Struct("<2sBBBBBddd")
_PROFILE = struct.Struct("<HHHHB")
_ALTAR = struct.Struct("<BB")

FLAG_NIBBLE = 1
FLAG_EXPLICIT_IDS = 2

ENC_EXACT = 0
ENC_NIBBLE = 1

# Compact distance encoding (4 bits per entry): code -> representative distance.
# Code 15 means unreachable. Distances above 45 are stored as 45.
NIBBLE_VALUES = (0, 1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 19, 24, 32, 45)
NIBBLE_INF = 15
# How many exact distances (0, 1, 2, ...) are rounded to each code; sums to 255.
_NIBBLE_RUNS = (1, 1, 1, 1, 1, 1, 2, 1, 2, 3, 3, 5, 6, 11, 216)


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


def danger_score(damage, health, enemy_damage, enemy_health):
    """How much the visible enemy champions threaten us (mirror of camp_scores).

    camp_scores():  damage / camp_health - camp_damage / health   (our advantage)
    danger_score(): enemy_damage / health - damage / enemy_health (their advantage)

    damage / health are ours (the squad in vision), enemy_damage / enemy_health
    the sum over the enemy champions in vision. No enemy in vision gives 0.0.
    Positive when the enemies are stronger than us, negative when we are.
    """
    if enemy_health <= 0:
        return 0.0
    return enemy_damage / max(health, 1) - damage / max(enemy_health, 1)


def altar_score(gems, threshold, dist, health, max_health, danger):
    """(gems - threshold) / dist * (max_health / health) * danger; 0.0 if unreachable."""
    if dist == math.inf:
        return 0.0
    # Distinct nodes sharing a tile would give dist 0; avoid dividing by zero.
    return (gems - threshold) / max(1.5 * dist, 1) * (max_health / max(health, 1)) * danger


def _u16(value):
    return max(0, min(U16_MAX, int(round(value))))


# ---------------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------------

def profile_key(node, stats):
    """Statistics of a camp that can be shared between camps: the stored profile."""
    health = int(stats["health"] + 0.5)
    damage = int(stats["damage"] + 0.5)
    gems = node["gems"]
    gold = node["gold"]
    n = node.get("n_camps", 1)
    n = 1 if n < 1 else (16 if n > 16 else n)
    return (health if health < U16_MAX else U16_MAX, damage if damage < U16_MAX else U16_MAX,
            gems if gems < U16_MAX else U16_MAX, gold if gold < U16_MAX else U16_MAX,
            (1 if node.get("gold_only") else 0) | ((n - 1) << 1))


def choose_encoding(n_camps, n_profiles, n_altars=0, explicit_ids=False):
    """ENC_EXACT, ENC_NIBBLE (smallest that fits in 1024 bytes), or None."""
    size = (_HEADER.size + n_profiles * _PROFILE.size
            + n_camps * (5 if explicit_ids else 3) + n_altars * _ALTAR.size
            + 2 * (n_camps + 1) + (n_camps + 7) // 8)
    entries = (n_camps + 1) * n_camps // 2
    if size + entries <= MAX_SIZE:
        return ENC_EXACT
    if size + (entries + 1) // 2 <= MAX_SIZE:
        return ENC_NIBBLE
    return None


def encode(nodes, camp_stats, encoding, tri_rows, nearest, value_priority, gold_priority,
           gold_only_value=0.0):
    """Encode the lookup tables as bytes.

    Args:
        nodes: node dicts in matrix order (S first, then camps, then altars).
               Camp nodes need "id", "gems", "gold" and optionally "gold_only"
               (value gold_only_value / dist); altar nodes need "coords".
        camp_stats: {camp id: {"coords", "health", "damage"}}.
        encoding: ENC_EXACT or ENC_NIBBLE (see choose_encoding()).
        tri_rows: list of n_camps + 1 bytes objects: row i holds the distances
               from node i (S, then the camps) to nodes i+1 .. n_camps, each
               0..254 or 255 for unreachable.
        nearest: list of n_camps + 1 (altar id or 0, distance byte): the nearest
               altar of S, then of every camp.
        value_priority, gold_priority: constants used for the priority score.

    Raises ValueError if the result exceeds the 1024 byte draft memory.
    """
    camps = [n for n in nodes if n["type"] == "camp"]
    altars = [n for n in nodes if n["type"] == "altar"]
    n_camps, n_altars = len(camps), len(altars)
    if n_camps > 255 or n_altars > 255 or len(nodes) != 1 + n_camps + n_altars:
        raise ValueError("bad node counts")
    # Order is guaranteed by the builder (spawn, camps, altars); check the ends only.
    if nodes[0]["type"] != "spawn" or (camps and nodes[1]["type"] != "camp") \
            or (altars and nodes[-1]["type"] != "altar"):
        raise ValueError("nodes must be ordered: spawn, camps, altars")
    if len(nearest) != n_camps + 1 or len(tri_rows) != n_camps + 1:
        raise ValueError("need one distance row and one nearest altar per node")

    # Camp statistics shared between camps (profiles).
    explicit_ids = [n["id"] for n in camps] != list(range(n_camps))
    profiles = {}
    camp_flat = []
    for node in camps:
        stats = camp_stats[node["id"]]
        profile = node.get("profile") or profile_key(node, stats)   # the builder may cache it
        index = profiles.get(profile)
        if index is None:
            index = profiles[profile] = len(profiles)
        if explicit_ids:
            camp_flat.append(node["id"])
        x, y = stats["coords"]
        camp_flat += (x, y, index)
    if len(profiles) > 255:
        raise ValueError("too many camp profiles")

    flags = FLAG_EXPLICIT_IDS if explicit_ids else 0
    if encoding == ENC_NIBBLE:
        flags |= FLAG_NIBBLE

    parts = [_HEADER.pack(MAGIC, VERSION, flags, n_camps, n_altars, len(profiles),
                          float(value_priority), float(gold_priority), float(gold_only_value))]
    for profile in profiles:               # dicts keep insertion order = index order
        parts.append(_PROFILE.pack(*profile))
    parts.append(struct.pack("<" + ("HBBB" if explicit_ids else "BBB") * n_camps, *camp_flat))
    for node in altars:
        x, y = node["coords"]
        parts.append(_ALTAR.pack(x, y))

    dists = b"".join(tri_rows)
    if len(dists) != (n_camps + 1) * n_camps // 2:
        raise ValueError("distance triangle has %d entries, expected %d"
                         % (len(dists), (n_camps + 1) * n_camps // 2))
    if flags & FLAG_NIBBLE:
        dists = _pack_nibbles(dists.translate(_to_code()))
    parts.append(dists)

    flat = []
    for altar_id, dist in nearest:
        flat += (altar_id, dist)
    parts.append(struct.pack("<" + "BB" * (n_camps + 1), *flat))
    mask = 0
    for k, node in enumerate(camps):
        if node.get("island"):
            mask |= 1 << k
    parts.append(mask.to_bytes((n_camps + 7) // 8, "little"))

    out = b"".join(parts)
    if len(out) > MAX_SIZE:
        raise ValueError("encoded lookup tables take %d bytes (max %d)" % (len(out), MAX_SIZE))
    return out


def _to_code():
    """256-byte table: exact distance byte -> 4-bit code (255 -> 15 unreachable)."""
    table = b"".join([bytes([code]) * run for code, run in enumerate(_NIBBLE_RUNS)])
    return table + bytes([NIBBLE_INF])


def _pack_nibbles(codes):
    """Pack 4-bit codes two per byte (first code in the high nibble)."""
    if len(codes) % 2:
        codes += b"\x00"
    if not codes:
        return b""
    high = int.from_bytes(codes[0::2], "big")
    low = int.from_bytes(codes[1::2], "big")
    # Every byte of `high` is < 16, so a whole-integer shift moves each byte's
    # code into its own high nibble without crossing byte boundaries.
    return ((high << 4) | low).to_bytes(len(codes) // 2, "big")


# ---------------------------------------------------------------------------
# Decoder
# ---------------------------------------------------------------------------

class LookupTables:
    """Decoded lookup tables. Matrix entries are computed on demand.

    nodes:       list of dicts {label, type, id, ...} in matrix order. Camp nodes
                 also have "coords", "gems", "gold", "gold_only"; altar nodes
                 have "coords".
    camp_stats:  Lookup Table 2, {camp id: {id, coords, health, damage}}.
    matrix:      Lookup Table 1 (built lazily, in full, on first access).
                 matrix[i][j] is the priority score if node j is a camp, else
                 the path distance; math.inf when unreachable or not stored
                 (altar-altar, and every camp/spawn-altar pair except the
                 nearest one) for non camp destinations, 0.0 for unreachable
                 camps and the diagonal.
    distances:   raw path distances (lazy; math.inf if unreachable or not
                 stored, 0 diagonal).

    Prefer entry() / distance() / best_camps_from() / nearest_altar(), which
    only touch what they need.
    """

    def __init__(self, nodes, camp_stats, dist_block, nibble, nearest,
                 value_priority, gold_priority, gold_only_value=0.0):
        self.nodes = nodes
        self.camp_stats = camp_stats
        self._dist = dist_block
        self._nibble = nibble
        self._nearest = nearest            # [(altar id, dist byte)]: S, then camps
        self._vp = value_priority
        self._gp = gold_priority
        self._gov = gold_only_value
        self._size = len(nodes)
        self._tri = sum([1 for n in nodes if n["type"] == "camp"]) + 1   # S + camps
        self._index = {n["label"]: i for i, n in enumerate(nodes)}
        self._matrix = None
        self._distances = None
        self._rows = {}                    # node index -> camp_scores() row (see _build_row)
        self._camp_info = None
        self._info = None
        self._islands = {n["label"] for n in nodes if n.get("island")}

    # -- raw access by index -------------------------------------------------

    def dist_at(self, i, j):
        """Raw path distance between node indices (math.inf if unreachable or not stored)."""
        if i == j:
            return 0
        if i > j:
            i, j = j, i
        tri = self._tri
        if j >= tri:
            # j is an altar: only the nearest altar of S / each camp is stored.
            if i >= tri:
                return math.inf
            altar_id, d = self._nearest[i]
            if altar_id != j - tri + 1:
                return math.inf
            return math.inf if d == INF_BYTE else d
        pos = i * (tri - 1) - i * (i - 1) // 2 + (j - i - 1)
        if self._nibble:
            b = self._dist[pos >> 1]
            code = b & 15 if pos & 1 else b >> 4
            return math.inf if code == NIBBLE_INF else NIBBLE_VALUES[code]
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

    def island_labels(self):
        """Camp labels only reachable by dashing over holes (Table 3)."""
        return self._islands

    def is_island(self, label):
        return label in self._islands

    def altar_labels(self):
        return [n["label"] for n in self.nodes if n["type"] == "altar"]

    def nearest_altar(self, label):
        """(altar label, distance) of the altar closest to S or to a camp, or None."""
        i = self._index[label]
        if i >= self._tri:
            return None                    # altars have no stored altar distances
        altar_id, d = self._nearest[i]
        if altar_id == 0 or d == INF_BYTE:
            return None
        return "A%d" % altar_id, d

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
        row = self._rows.get(i)
        if row is None:
            row = self._rows[i] = self._build_row(i)
        return {label: entry * (damage / camp_health - camp_damage / health)
                for label, entry, camp_health, camp_damage, _reachable, _n in row}

    def best_camp_from(self, src, damage, health, excluded=(), advantage_fn=None):
        """First camp label of best_camps_from() that is not excluded and is reachable (None if none).

        Same answer as walking best_camps_from() and skipping excluded / unreachable
        labels, in a single pass without scoring-and-sorting every camp.
        """
        i = self._index[src]
        health = max(health, 1)
        row = self._rows.get(i)
        if row is None:
            row = self._rows[i] = self._build_row(i)
        best = None
        best_key = None
        for label, entry, camp_health, camp_damage, reachable, n_mon in row:
            if not reachable or label in excluded:
                continue
            if advantage_fn is not None:        # fight model: emblems, shields, heals, stuns
                advantage = advantage_fn(camp_health, camp_damage, n_mon)
            else:
                advantage = damage / camp_health - camp_damage / health
            if advantage < 0:
                key = (0, advantage)            # less negative = better
            else:
                key = (1, entry * advantage)
            if best_key is None or key > best_key:
                best, best_key = label, key
        return best

    def _build_row(self, i):
        """[(camp label, table1 entry from node i, camp health, camp damage, reachable)] for every camp but i.

        The entries depend only on the node, so each row is built once. The
        distance decoding of dist_at() / camp_priority() is inlined: this runs
        in the bot, where every Python operation costs fuel.
        """
        if self._camp_info is None:
            info = []
            for j, node in enumerate(self.nodes):
                if node["type"] != "camp":
                    continue
                stats = self.camp_stats[node["id"]]
                if node["gold_only"]:
                    value = self._gov
                else:
                    value = self._vp * (node["gems"] + self._gp * node["gold"])
                info.append((j, node["label"], value, stats["health"], stats["damage"],
                         stats.get("n", 1)))
            self._camp_info = info
        tri = self._tri
        row = []
        if i >= tri:                                # altar source: generic path
            for j, label, value, camp_health, camp_damage, n_mon in self._camp_info:
                row.append((label, self.entry_at(i, j), camp_health, camp_damage,
                            self.dist_at(i, j) != math.inf, n_mon))
            return row
        dist = self._dist
        nibble = self._nibble
        inf = math.inf
        for j, label, value, camp_health, camp_damage, n_mon in self._camp_info:
            if j == i:
                continue
            a, b = (i, j) if i < j else (j, i)
            pos = a * (tri - 1) - a * (a - 1) // 2 + (b - a - 1)
            if nibble:
                byte = dist[pos >> 1]
                code = byte & 15 if pos & 1 else byte >> 4
                d = inf if code == NIBBLE_INF else NIBBLE_VALUES[code]
            else:
                byte = dist[pos]
                d = inf if byte == INF_BYTE else byte
            if d == inf:
                row.append((label, 0.0, camp_health, camp_damage, False, n_mon))
            else:
                row.append((label, value / max(d, 1), camp_health, camp_damage, True, n_mon))
        return row

    def altar_scores(self, src, gems, threshold, health, max_health, danger):
        """{altar label: score} for the altar saved for src (S or a camp), node -> altar.

        score = (gems - threshold) / dist_to_altar * (max_health / health) * danger

        Only the NEAREST altar of src is stored, so the result has at most one
        entry (empty when no altar is reachable). A score <= 0 means "keep
        fighting" (not enough gems, or no danger); the bigger it is, the more
        urgent it is to go and tribute. See danger_score() for `danger`.
        """
        nearest = self.nearest_altar(src)
        if nearest is None:
            return {}
        label, dist = nearest
        return {label: altar_score(gems, threshold, dist, health, max_health, danger)}

    def best_rate(self, src, summary, excluded=(), islands=None, limit=None, capture=5.0, win=1.0):
        """(rate, label) of the best camp by loot per round: value / (travel + fight time + capture).

        summary: fightmodel.SquadSummary of the group that goes. Only camps it beats count.
        islands: True = only island camps, False = only walkable ones, None = both.
        limit: shortlist the N best by static value/dist first (cheap in Python fuel).
        """
        i = self._index[src]
        row = self._rows.get(i)
        if row is None:
            row = self._rows[i] = self._build_row(i)
        isl = self._islands
        cands = [(item[1], item[0]) for item in row
                 if item[4] and item[0] not in excluded
                 and (islands is None or (item[0] in isl) == islands)]
        if limit:
            cands.sort(reverse=True)
            cands = cands[:limit]
        if self._info is None:
            self._info = {t[1]: (t[0], t[2], t[3], t[4], t[5]) for t in self._camp_info}
        best_rate, best = 0.0, None
        for _, label in cands:
            j, value, health, damage, n_mon = self._info[label]
            d = self.dist_at(i, j)
            if d == math.inf:
                continue
            dps, hp, incoming = summary.evaluate(health, damage, n_mon)
            if dps <= 0 or dps * hp < incoming * health * win:
                continue
            rate = value / (d + health / dps + capture)
            if rate > best_rate:
                best_rate, best = rate, label
        return best_rate, best

    def best_camps_from(self, src, damage, health):
        """Camp labels from src.

        A non-negative fight term (damage / camp_health - camp_damage / health)
        beats every negative one, ordered by the full score entry * fight term,
        highest first. A negative fight term ignores the lookup entry and the
        one closest to 0 comes first.
        """
        i = self._index[src]
        health = max(health, 1)
        row = self._rows.get(i)
        if row is None:
            row = self._rows[i] = self._build_row(i)
        keyed = []
        for n, (label, entry, camp_health, camp_damage, _r, _m) in enumerate(row):
            advantage = damage / camp_health - camp_damage / health
            key = (0, advantage) if advantage < 0 else (1, entry * advantage)
            keyed.append((key, -n, label))
        keyed.sort(reverse=True)
        return [item[2] for item in keyed]

    def camp(self, label):
        """Statistics record of a camp node label."""
        return self.camp_stats[self.nodes[self._index[label]]["id"]]


def decode(data):
    """Decode bytes produced by encode(); raises ValueError if malformed.

    Trailing bytes after the tables are ignored (the engine pads the draft
    memory to 1024 bytes).
    """
    data = bytes(data)
    if len(data) < _HEADER.size:
        raise ValueError("lookup tables too short (%d bytes)" % len(data))
    (magic, version, flags, n_camps, n_altars, n_profiles,
     value_priority, gold_priority, gold_only_value) = _HEADER.unpack_from(data, 0)
    if magic != MAGIC or version != VERSION:
        raise ValueError("not lookup tables (bad magic/version, %d bytes)" % len(data))
    pos = _HEADER.size

    profiles = [_PROFILE.unpack_from(data, pos + k * _PROFILE.size) for k in range(n_profiles)]
    pos += n_profiles * _PROFILE.size

    explicit_ids = bool(flags & FLAG_EXPLICIT_IDS)
    camp_fmt = struct.Struct("<" + ("HBBB" if explicit_ids else "BBB"))
    nodes = [{"label": "S", "type": "spawn", "id": 0}]
    camp_stats = {}
    for k in range(n_camps):
        rec = camp_fmt.unpack_from(data, pos + k * camp_fmt.size)
        cid = rec[0] if explicit_ids else k
        x, y, profile = rec[-3:]
        health, damage, gems, gold, flag = profiles[profile]
        n_mon = (flag >> 1) + 1
        nodes.append({"label": "M%d" % cid, "type": "camp", "id": cid,
                      "coords": (x, y), "gems": gems, "gold": gold,
                      "gold_only": bool(flag & 1), "n_mon": n_mon, "island": False})
        camp_stats[cid] = {"id": cid, "coords": (x, y), "health": health, "damage": damage,
                           "n": n_mon}
    pos += n_camps * camp_fmt.size
    for n in range(1, n_altars + 1):
        x, y = _ALTAR.unpack_from(data, pos)
        pos += _ALTAR.size
        nodes.append({"label": "A%d" % n, "type": "altar", "id": n, "coords": (x, y)})

    nibble = bool(flags & FLAG_NIBBLE)
    expected = (n_camps + 1) * n_camps // 2
    if nibble:
        expected = (expected + 1) // 2
    extras = 2 * (n_camps + 1) + (n_camps + 7) // 8
    if len(data) - pos < expected + extras:
        raise ValueError("lookup tables have wrong distance block size (%d bytes, need %d)"
                         % (len(data) - pos, expected + extras))
    block = data[pos:pos + expected]
    pos += expected

    flat = struct.unpack_from("<" + "BB" * (n_camps + 1), data, pos)
    nearest = list(zip(flat[0::2], flat[1::2]))
    pos += 2 * (n_camps + 1)
    mask = int.from_bytes(data[pos:pos + (n_camps + 7) // 8], "little")
    for k, node in enumerate(nodes[1:1 + n_camps]):
        node["island"] = bool((mask >> k) & 1)

    return LookupTables(nodes, camp_stats, block, nibble, nearest,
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