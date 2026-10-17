"""Constants and tiny helpers shared by helper.py and camp_fight.py.

Keeping them here removes the circular import between the two modules
(helper needs the squad bytes, camp_fight needs helper's squad statistics).
"""
import sys

import cambc

CT = cambc.ChampionType
Team = cambc.Team

CD = cambc.ChampionDraft

# Draft order -> bodies it creates. draft.py reads this same list.
ROSTER = [
    (CD.RYTH,            (CT.RYTH,)),
    (CD.TAVI,            (CT.TAVI,)),
    (CD.VENDETTA,        (CT.VENDETTA,)),
    (CD.CASSI_AND_ISSAC, (CT.CASSI, CT.ISSAC)),
    (CD.STELLAR,         (CT.STELLAR,)),
]

# Who captures first, best first. Champions not in the squad are skipped.
CAPTURE_PRIORITY = [CT.VENDETTA, CT.ISSAC, CT.TAVI, CT.RYTH, CT.STELLAR, CT.CASSI]

SQUAD = []       # filled in place, NEVER rebound (other modules import this list object)
MAX_BODIES = 8   # one bit per champion in a shared-memory byte

# item: 5 shards bought once. field=True: buys away from spawn (Tavi only).
BUILD = {
    CT.RYTH:     dict(item=cambc.ItemType.POWER_SHARD_OF_HEALTH,   field=False),
    CT.TAVI:     dict(item=cambc.ItemType.POWER_SHARD_OF_STRENGTH, field=True),
    CT.VENDETTA: dict(item=cambc.ItemType.POWER_SHARD_OF_STRENGTH, field=False),
    CT.STELLAR:  dict(item=cambc.ItemType.POWER_SHARD_OF_FOCUS,    field=False),
    CT.CASSI:    dict(item=cambc.ItemType.POWER_SHARD_OF_FOCUS,    field=False),
    CT.ISSAC:    dict(item=cambc.ItemType.POWER_SHARD_OF_STRENGTH, field=False),
}

# Shared memory layout (8 bytes available, one bit per squad member in the flag bytes):
ARRIVED_BYTE = 0     # bitmask: squad members standing on a valid attack tile of TARGET_ID (recomputed every turn)
DEAD_BYTE = 1        # bitmask of dead squad members
MILESTONES_BYTE = 2  # bitmask: bit i = squad member i completed its 150g emblem milestone
UNSYNC_BYTE = 3      # bitmask of unsynced squad members
TARGET_ID_BYTE = 4   # camp index the squad is fighting now. NONE = the leader must pick
CAPTURE_ID_BYTE = 5  # camp index waiting to be captured. NONE = none
CAPTURER_BYTE = 6    # SQUAD index of the elected capturer. NONE = none
PLAN_SEQ_BYTE = 7    # counter, +1 every time TARGET_ID is published (never 0 once started)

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
    SQUAD[:] = [c for d, bodies in ROSTER if d in mine for c in bodies]
    assert len(SQUAD) <= MAX_BODIES


def full_mask():
    return (1 << len(SQUAD)) - 1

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

def my_index():
    """SQUAD index of this champion, or NONE if it is not part of the squad."""
    name = cambc.me().champion_name()
    return SQUAD.index(name) if name in SQUAD else NONE


def _my_bit():
    index = my_index()
    return 1 << index if index != NONE else 0


def _set_flag(byte, value):
    """Set or clear this champion's bit in a shared memory byte."""
    bit = _my_bit()
    current = cambc.shared_memory[byte]
    cambc.shared_memory[byte] = ((current | bit) if value else (current & ~bit)) & 0xFF


def _is_dead(name) -> bool:
    if name not in SQUAD:
        return False
    return bool(cambc.shared_memory[DEAD_BYTE] & (1 << SQUAD.index(name)))


def safe_move(me, delta):
    """me.move() that never raises.

    The engine raises "Known occupied destination" when the tile turns out to be
    occupied by a unit we had not seen when planning (e.g. an ally revealed by
    vision changing after a dash or an earlier move this turn). The turn must not
    be aborted for that: just report that we did not move.
    """
    try:
        return me.move(delta)
    except Exception:
        return False
