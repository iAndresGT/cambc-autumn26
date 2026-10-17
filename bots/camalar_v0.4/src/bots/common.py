"""Constants and tiny helpers shared by helper.py and camp_fight.py.

Keeping them here removes the circular import between the two modules
(helper needs the squad bytes, camp_fight needs helper's squad statistics).
"""
import sys

import cambc

CT = cambc.ChampionType
Team = cambc.Team

# Champions that take part in the fight (edit to match the draft).
SQUAD = [CT.RYTH, CT.TAVI, CT.VENDETTA]
FULL_MASK = (1 << len(SQUAD)) - 1

# Shared memory layout (8 bytes available):
ARRIVED_BYTE = 0     # bitmask: squad members standing on a valid attack tile of TARGET_ID (recomputed every turn)
DEAD_BYTE = 1        # bitmask of dead squad members (bits 0-3); bits 4-7 (UNSYNC_SHIFT): unsynced members
MILESTONES_BYTE = 2  # bitmask: bit i = squad member i completed its 150g emblem milestone
ROTATION_BYTE = 3    # counter for post-milestone gold camps (round-robin over the squad)
TARGET_ID_BYTE = 4   # camp index the squad is fighting now. NONE = the leader must pick
CAPTURE_ID_BYTE = 5  # camp index waiting to be captured. NONE = none
CAPTURER_BYTE = 6    # SQUAD index of the elected capturer. NONE = none
PLAN_SEQ_BYTE = 7    # counter, +1 every time TARGET_ID is published (never 0 once started)

NONE = 255           # "no value" marker for TARGET_ID / CAPTURE_ID / CAPTURER
UNSYNC_SHIFT = 4     # an unsynced squad member has bit (UNSYNC_SHIFT + index) set in DEAD_BYTE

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


def _set_flag(byte, value, shift=0):
    """Set or clear this champion's bit (shifted by `shift`) in a shared memory byte."""
    bit = _my_bit() << shift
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
