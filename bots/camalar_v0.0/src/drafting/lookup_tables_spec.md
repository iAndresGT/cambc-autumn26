# Lookup Tables

## 1. Strategic Distance and Priority Matrix

### Purpose

Build a square lookup matrix describing the real path distance between the spawn, every `monster_camp`, and every altar. For destinations that are `monster_camp` nodes, store a priority score instead of the raw distance.

### Nodes

Each row and each column represents one lookup node. Include:

1. The ally spawn.
2. Every **monster camp group**, treated as one camp even if the game represents it as multiple separate `monster_camp` objects.
3. Every altar.

A camp group is the logical unit for both lookup tables. Its member `monster_camp` objects must not create separate lookup nodes or separate statistics records.

Use a consistent node ordering for both rows and columns. Each node must have a stable label/type so its row and column can be identified.

Suggested labels:
- `S`: ally spawn.
- `M<id>`: monster camp group, using the same group ID as Lookup Table 2.
- `A<id>`: altar, using a stable altar ID.

If an altar consists of multiple connected altar tiles, treat the connected group as one altar node.

### Matrix entry

Let `i` be the source node (row) and `j` the destination node (column). Let `dist(i, j)` be the shortest reachable path distance from `i` to `j`.

If the destination `j` is a monster camp group, calculate:

```text
v[i][j] = VALUE_PRIORITY
          * (camp_group.gem_value()
             + GOLD_PRIORITY * camp_group.gold_value())
          / dist(i, j)
```

Here, `camp_group` is the logical camp represented by destination node `j`, including all of its member `monster_camp` objects. Use the group's aggregate gem and gold values.

If the destination `j` is **not** a `monster_camp` (the spawn or an altar), store only the distance:

```text
v[i][j] = dist(i, j)
```

The matrix is directional because the value for a camp destination is based on the destination camp's value. Therefore, `v[i][j]` does not necessarily equal `v[j][i]`.

### Distance requirements

- Distance must be a real path distance, not straight-line or Euclidean distance.
- The path calculation must account for barriers, walls, and void/holes that cannot be traversed.
- Use the game's pathfinding/distance-field mechanism where possible.
- If a node represents multiple valid tiles, define the node-to-node distance as the shortest reachable distance between any valid source tile and any valid destination tile.
- For the spawn, use the ally spawn region as its set of tiles.
- For an altar, use the valid walkable tiles from which the altar can be reached/interacted with, if the game defines an interaction range.
- If a destination cannot be reached, represent its distance as infinity (`math.inf`). For a camp destination, avoid dividing by infinity; define its stored priority score as `0.0`.
- Define the diagonal explicitly. Recommended: `v[i][i] = 0.0`.

### Configuration constants

Use the configured constants:

```python
VALUE_PRIORITY = 2
GOLD_PRIORITY = 0.2
```

These values are configuration parameters and should be adjustable without changing the table-building logic.

### Output

The table builder should return the node labels/metadata and the square matrix. The row and column ordering must match exactly.

Example layout:

| From / To | Spawn | Camp M1 | Camp M2 | Altar A1 |
|---|---:|---:|---:|---:|
| Spawn | 0 | priority score | priority score | distance |
| Camp M1 | distance | 0 | priority score | distance |
| Camp M2 | distance | priority score | 0 | distance |
| Altar A1 | distance | priority score | priority score | 0 |

The entries shown as `priority score` use the formula above; entries shown as `distance` contain only the path distance.

---

## 2. Monster Camp Statistics Lookup Table

### Purpose

Store one record for every monster camp group, containing its identity, coordinates, effective health, and total damage. A group contributes exactly one record even if it contains multiple underlying `monster_camp` objects.

### Fields

| Field | Meaning |
|---|---|
| `id` | Stable ID of the monster camp. Must be the same ID used to identify that camp in Lookup Table 1. |
| `coords` | Coordinates of the monster camp. Use the coordinate representation expected by the game API. |
| `health` | Sum of health for entities in the camp whose `strength > 0`, with a minimum stored value of `1`. |
| `strength` | Sum of the strength values of **all** entities in the camp, regardless of their strength. |

### Calculations

For a given monster camp group, aggregate the entities from all member `monster_camp` objects, then calculate:

```text
health = max(1, sum(entity.max_health() for entity in camp_group
                    if entity.strength() > 0))

strength = sum(entity.strength() for entity in camp_group)
```

Only entities with `strength > 0` contribute to `health`. Every entity contributes to `strength`.

### Identity and consistency

- Assign or obtain one stable ID for each monster camp group.
- Reuse that exact group ID in both lookup tables.
- The camp node in the matrix should reference the same group ID as its record in the statistics table.
- Do not assign separate lookup IDs to member `monster_camp` objects within the same group.
- Do not rely on a list index unless the game guarantees that the ordering is stable. If list indices are used as group IDs, document that convention and apply it consistently.
- Ensure every camp group represented in the matrix has exactly one corresponding statistics record, and vice versa.

### Example record

```json
{
  "id": 1,
  "coords": [12, 7],
  "health": 35,
  "damage": 11
}
```

The numbers above are illustrative only.

---

## 3. Consistency and Validation Requirements

1. The matrix must be square: its number of rows and columns must equal the number of nodes.
2. Row labels and column labels must use the same node ordering.
3. Every monster camp group must be identifiable by the same stable group ID in both tables; member objects within one group must not be treated as separate lookup camps.
4. Distances must respect impassable barriers and void/holes.
5. Unreachable nodes must be handled explicitly; do not allow division by infinity or accidental invalid values.
6. Camp health must be at least `1`.
7. Camp damage must include every entity in the camp.
8. The destination-node type determines whether a matrix entry stores a priority score or a raw distance.
