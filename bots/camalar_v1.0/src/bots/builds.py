"""Build configurations for all champions.

Defines the purchase order of shards/emblems for each champion.
Easy to modify and experiment with different builds.
"""
from typing import Optional, Tuple
import cambc

IT = cambc.ItemType
CT = cambc.ChampionType

# =============================================================================
# Shard Aliases (7 families x 3 stats: Strength, Health, Focus)
# =============================================================================

# --- Strength ---
POWER_STR        = IT.POWER_SHARD_OF_STRENGTH
DURABILITY_STR   = IT.DURABILITY_SHARD_OF_STRENGTH
MONSTER_STR      = IT.MONSTER_SHARD_OF_STRENGTH
TREASURE_STR     = IT.TREASURE_SHARD_OF_STRENGTH
JUNGLE_STR       = IT.JUNGLE_SHARD_OF_STRENGTH
HOME_STR         = IT.HOME_SHARD_OF_STRENGTH
BRUISER_STR      = IT.BRUISER_SHARD_OF_STRENGTH

# --- Health ---
POWER_HP         = IT.POWER_SHARD_OF_HEALTH
DURABILITY_HP    = IT.DURABILITY_SHARD_OF_HEALTH
MONSTER_HP       = IT.MONSTER_SHARD_OF_HEALTH
TREASURE_HP      = IT.TREASURE_SHARD_OF_HEALTH
JUNGLE_HP        = IT.JUNGLE_SHARD_OF_HEALTH
HOME_HP          = IT.HOME_SHARD_OF_HEALTH
BRUISER_HP       = IT.BRUISER_SHARD_OF_HEALTH

# --- Focus ---
POWER_FOCUS      = IT.POWER_SHARD_OF_FOCUS
DURABILITY_FOCUS = IT.DURABILITY_SHARD_OF_FOCUS
MONSTER_FOCUS    = IT.MONSTER_SHARD_OF_FOCUS
TREASURE_FOCUS   = IT.TREASURE_SHARD_OF_FOCUS
JUNGLE_FOCUS     = IT.JUNGLE_SHARD_OF_FOCUS
HOME_FOCUS       = IT.HOME_SHARD_OF_FOCUS
BRUISER_FOCUS    = IT.BRUISER_SHARD_OF_FOCUS

# All emblem indices in item_count() (odd indices from 1 to 41)
EMBLEM_INDICES = tuple(range(1, 42, 2))
SHARD_INDICES = tuple(range(0, 42, 2))


def shard_to_emblem(shard: int) -> int:
    """Return the emblem item ID corresponding to a shard item ID."""
    return shard + 1


def count_completed_emblems(item_counts: list[int]) -> int:
    """Total count of completed emblems in an item_count() array."""
    # Slices run in C: the per-index generators cost ~60k fuel per call.
    return 5 * sum(item_counts[1:42:2]) + sum(item_counts[0:42:2])


# =============================================================================
# Champion Builds Configuration
#
# Each champion has:
# - 'items': ordered list of shard types (5 shards are bought to complete
#            each emblem before proceeding to the next).
# - 'repeat': shard type to buy indefinitely after finishing the list.
# - 'field': True if the champion can shop anywhere (Tavi only).
# =============================================================================

BUILDS = {
    # Vendetta: Melee assassin/brawler (Strength & Health)
    CT.VENDETTA: {
        "items": [
            POWER_STR,  
            TREASURE_STR,      # 1. Power: basic attack damage growth
            DURABILITY_HP,    # 2. Durability: -10% incoming damage
            MONSTER_STR,      # 3. Monster: +10% damage to camps
            JUNGLE_HP,        # 4. Jungle: -30% damage from camps 
            HOME_HP,          # 6. Home: recall in 3 turns instead of 5
            BRUISER_STR,      # 7. Bruiser: stat spread
        ],
        "repeat": POWER_STR,
        "field": False,
    },

    # Ryth: Melee tank / stunner (Health & Strength)
    CT.RYTH: {
        "items": [
            DURABILITY_HP,    # 1. Durability: tankiness
            TREASURE_HP,         # 2. Power: massive max health
            POWER_HP,       # 3. Monster: camp damage
            JUNGLE_HP,        # 4. Jungle: jungle damage reduction
            MONSTER_HP,      # 5. Treasure: extra gold
            HOME_HP,          # 6. Home: quick recall
            BRUISER_HP,       # 7. Bruiser
        ],
        "repeat": POWER_HP,
        "field": False,
    },

    # Tavi: Ranged marksman / field shopper (Strength & Health)
    CT.TAVI: {
        "items": [
            POWER_FOCUS,        # 1. Power: attack damage
            TREASURE_FOCUS,     # 2. Treasure: accelerate gold
            MONSTER_HP,      # 3. Monster: camp clearing
            DURABILITY_FOCUS,    # 4. Durability: defense
            JUNGLE_FOCUS,        # 5. Jungle: camp defense
            HOME_HP,          # 6. Home: recall speed
            BRUISER_FOCUS,      # 7. Bruiser
        ],
        "repeat": POWER_FOCUS,
        "field": True,       # Can buy in the field!
    },

    # Cassi: Mage / caster (Focus & Health)
    CT.CASSI: {
        "items": [
            POWER_FOCUS,      # 1. Power: spell focus
            TREASURE_FOCUS,    # 2. Durability: survivability
            MONSTER_HP,    # 3. Monster: camp damage
            DURABILITY_FOCUS,   # 4. Treasure: gold
            JUNGLE_FOCUS,        # 5. Jungle: camp resistance
            HOME_HP,          # 6. Home: recall
            BRUISER_FOCUS,    # 7. Bruiser
        ],
        "repeat": POWER_FOCUS,
        "field": False,
    },

    # Issac: Melee partner to Cassi (Health & Strength)
    CT.ISSAC: {
        "items": [
            DURABILITY_HP,    # 1. Durability: keep pair alive
            POWER_STR,        # 2. Power: physical damage
            MONSTER_STR,      # 3. Monster: camp clear
            JUNGLE_HP,        # 4. Jungle: camp defense
            TREASURE_STR,     # 5. Treasure: gold
            HOME_HP,          # 6. Home: recall
            BRUISER_STR,      # 7. Bruiser
        ],
        "repeat": POWER_STR,
        "field": False,
    },

    # Stellar: Burst mage (Focus & Health)
    CT.STELLAR: {
        "items": [
            POWER_FOCUS,      # 1. Power: spell burst
            DURABILITY_HP,    # 2. Durability: defense
            MONSTER_FOCUS,    # 3. Monster: camp clear
            TREASURE_FOCUS,   # 4. Treasure: gold
            JUNGLE_FOCUS,        # 5. Jungle: defense
            HOME_HP,          # 6. Home: recall
            BRUISER_FOCUS,    # 7. Bruiser
        ],
        "repeat": POWER_FOCUS,
        "field": False,
    },

    # Ren: Melee assassin/brawler (Strength & Health)
    CT.REN: {
        "items": [
            DURABILITY_HP,    # 1. Durability: tankiness
            TREASURE_HP,         # 2. Power: massive max health
            POWER_HP,       # 3. Monster: camp damage
            JUNGLE_HP,        # 4. Jungle: jungle damage reduction
            MONSTER_HP,      # 5. Treasure: extra gold
            HOME_HP,          # 6. Home: quick recall
            BRUISER_HP,       # 7. Bruiser
        ],
        "repeat": POWER_HP,
        "field": False,
    },
}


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

    # Track how many of each emblem type are expected in the target list
    emblem_demand = {}
    for shard in cfg["items"]:
        emblem = shard_to_emblem(shard)
        emblem_demand[emblem] = emblem_demand.get(emblem, 0) + 1
        current_emblems = items[emblem]
        if current_emblems < emblem_demand[emblem]:
            # This emblem step in the build is not yet completed.
            shards_held = items[shard] % 5
            needed = 5 - shards_held
            return (shard, needed)

    # All build list items completed -> buy the repeat emblem indefinitely
    repeat_shard = cfg.get("repeat")
    if repeat_shard is not None:
        shards_held = items[repeat_shard] % 5
        needed = 5 - shards_held
        return (repeat_shard, needed)

    return None
