"""Build configurations, derived from bots/roster.py (edit the builds THERE).

Keeps the shard aliases importable from here for old code.
"""
from typing import Optional, Tuple
import cambc

from bots.shards import *          # noqa: F401,F403  (aliases)
from bots import roster

IT = cambc.ItemType
CT = cambc.ChampionType

EMBLEM_INDICES = tuple(range(1, 42, 2))
SHARD_INDICES = tuple(range(0, 42, 2))


def shard_to_emblem(shard: int) -> int:
    """Return the emblem item ID corresponding to a shard item ID."""
    return shard + 1


def count_completed_emblems(item_counts: list[int]) -> int:
    """Total count of completed emblems in an item_count() array."""
    # Slices run in C: the per-index generators cost ~60k fuel per call.
    return 5 * sum(item_counts[1:42:2]) + sum(item_counts[0:42:2])


# 'items': ordered shard types (5 shards complete each emblem);
# 'repeat': shard bought forever afterwards; 'field': can shop anywhere (Tavi).
BUILDS = {ct: {"items": list(s.build), "repeat": s.repeat, "field": s.field_shop}
          for ct, s in roster.SPECS.items()}


def get_next_purchase(me) -> Optional[Tuple[int, int]]:
    """Determine the next shard to buy and how many are needed to complete its emblem.

    Returns:
        (shard_item_id, count_needed_to_complete_emblem) or None if no build.
    """
    name = me.champion_name()
    cfg = BUILDS.get(name)
    if cfg is None:
        return None

    try:
        items = me.item_count()
    except Exception:
        return None

    emblem_demand = {}
    for shard in cfg["items"]:
        emblem = shard_to_emblem(shard)
        emblem_demand[emblem] = emblem_demand.get(emblem, 0) + 1
        current_emblems = items[emblem]
        if current_emblems < emblem_demand[emblem]:
            shards_held = items[shard] % 5
            needed = 5 - shards_held
            return (shard, needed)

    repeat_shard = cfg.get("repeat")
    if repeat_shard is not None:
        shards_held = items[repeat_shard] % 5
        needed = 5 - shards_held
        return (repeat_shard, needed)

    return None
