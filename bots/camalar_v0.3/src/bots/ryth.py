"""Ryth: melee tank and stunner, target clearing and capture."""
import cambc
from cambc import game_map
from bots.camp_fight import (
    clear_camp, report_dead, focused_camp, has_arrived,
    blocked_tiles, tiles_around, safe_move, MILESTONES_BYTE, SQUAD
)

import bots.helper as helper
from drafting import lookup_codec

Team = cambc.Team

CHAMPION_DAMAGE = 68.8
CHAMPION_HEALTH = 1200

current_node = "S"
cleared_nodes = {}  # label -> round when that camp is alive again

log = helper.log


# Next target computed ahead of time while the squad is still together:
#   precomputed[from_label] = (label, (x, y)) or None (nothing reachable)
precomputed = {}
_precomputed_for = set()


def compute_targets(use_precomputed=False):
    """Next target(s) as a list of positions.

    With use_precomputed, returns the plan prepared by precompute_next() instead
    of recomputing it now (when allies may be out of vision).
    """
    tables = lookup_codec.load()

    if tables:
        if use_precomputed and current_node in precomputed:
            picked = precomputed.pop(current_node)
            if picked is not None and picked[0] not in helper.unavailable(cleared_nodes):
                label, (x, y) = picked
                log("Target (precomputed)", label, (x, y), "from", current_node)
                return [cambc.Vec2(x, y)]
        else:
            precomputed.clear()
            _precomputed_for.clear()

        picked = helper.pick_next_target(tables, current_node, helper.unavailable(cleared_nodes))
        if picked is not None:
            label, (x, y) = picked
            log("Target", label, (x, y), "from", current_node)
            return [cambc.Vec2(x, y)]

        return []
    wolves = []
    for group in game_map.camp_groups():
        for camp in group.camps():
            if camp.is_wolf():
                wolves.append(camp.spawn_position())
    return wolves


def precompute_next(target):
    """Pick the camp after `target` now, with the squad's stats as seen now."""
    key = (target.x, target.y)
    if key in _precomputed_for:
        return
    _precomputed_for.add(key)

    tables = lookup_codec.load()
    if not tables:
        return
    for label in tables.camp_labels():
        if tables.camp(label)["coords"] == key:
            precomputed[label] = helper.pick_next_target(tables, label, helper.unavailable(cleared_nodes) | {label})
            return

def mark_cleared(target):
    """Make the camp defeated at `target` the current node (lookup tables only)."""
    global current_node
    tables = lookup_codec.load()
    if not tables:
        return False
    for label in tables.camp_labels():
        if tables.camp(label)["coords"] == (target.x, target.y):
            current_node = label
            cleared_nodes[label] = helper.respawn_round(target)
            return True
    return False


def move_towards(target):
    me = cambc.me()
    if not me.can_move():
        return False

    focus = focused_camp(target)
    aim_pos = focus.position() if focus is not None else target

    blocked = blocked_tiles(target)
    goals = tiles_around(aim_pos, me.attack_range()) & ~blocked
    if goals.is_empty():
        return False

    field = cambc.DistanceField()
    field.compute(blocked, goals, cambc.Bitboard())
    direction = field.next_move_from(me.position())
    if direction is None:
        return False
    return safe_move(me, direction)


class Ryth:
    def __init__(self):
        self.targets = None
        self.index = 0
        self.bought_emblem = False

    def play_turn(self):
        me = cambc.me()

        report_dead(not me.is_alive())
        helper.observe_allies()

        if not me.is_alive() or me.is_recalling():
            return

        at_home = game_map.spawn_region(Team.ALLY).is_set(me.position())

        # Buy 5 Health shards at spawn once, then never buy or recall again
        if at_home and not self.bought_emblem and me.gold_count() >= 150:
            try:
                me.buy(cambc.ItemType.POWER_SHARD_OF_HEALTH, 5)
                self.bought_emblem = True
            except Exception:
                pass

        # At home, (re)compute the targets
        if at_home and (self.targets is None or self.index >= len(self.targets)):
            self.targets = compute_targets()
            self.index = 0

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if helper.save_gems(current_node):
            return

        # Milestone recall: recall to base once when 150g is reached to buy Jungle Emblem
        milestones = cambc.shared_memory[MILESTONES_BYTE]
        ryth_done = bool(milestones & (1 << SQUAD.index(cambc.ChampionType.RYTH)))
        if ryth_done and not self.bought_emblem and not at_home:
            me.recall()
            return

        if self.targets is None:
            return

        if self.index < len(self.targets):
            target = self.targets[self.index]

            if not has_arrived(target):
                move_towards(target)

            if has_arrived(target):
                precompute_next(target)  # save squad stats while still together
                if clear_camp(target):
                    self.index += 1
                    if mark_cleared(target):
                        self.targets = compute_targets(use_precomputed=True)
                        self.index = 0

        # No targets left: recall home
        if self.index >= len(self.targets):
            if not game_map.spawn_region(Team.ALLY).is_set(me.position()):
                me.recall()