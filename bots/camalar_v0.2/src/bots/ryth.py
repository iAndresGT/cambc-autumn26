"""Ryth: melee tank and stunner, target clearing and capture."""
import cambc
import math
import sys
from cambc import game_map
from bots.camp_fight import (
    clear_camp, report_dead, focused_camp, has_arrived,
    blocked_tiles, tiles_around, MILESTONES_BYTE, SQUAD
)

from drafting import lookup_codec

Team = cambc.Team

CHAMPION_DAMAGE = 68.8
CHAMPION_HEALTH = 1200

current_node = "S"
cleared_nodes = set()

def log(*args):
    print("[draft]", *args, flush=True)
    print("[draft-err]", *args, file=sys.stderr, flush=True)


def compute_targets():
    """Next target(s) as a list of positions."""
    tables = lookup_codec.load()

    if tables:
        for label in tables.best_camps_from(current_node, CHAMPION_DAMAGE, CHAMPION_HEALTH):
            if label in cleared_nodes:
                continue
            if tables.distance(current_node, label) == math.inf:
                continue
            x, y = tables.camp(label)["coords"]
            log("Target", label, (x, y), "from", current_node)
            return [cambc.Vec2(x, y)]

        return []

    wolves = []
    for group in game_map.camp_groups():
        for camp in group.camps():
            if camp.is_wolf():
                wolves.append(camp.spawn_position())
    return wolves


def mark_cleared(target):
    """Make the camp defeated at `target` the current node (lookup tables only)."""
    global current_node
    tables = lookup_codec.load()
    if not tables:
        return False
    for label in tables.camp_labels():
        if tables.camp(label)["coords"] == (target.x, target.y):
            current_node = label
            cleared_nodes.add(label)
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
    return me.move(direction)


class Ryth:
    def __init__(self):
        self.targets = None
        self.index = 0
        self.bought_emblem = False

    def play_turn(self):
        me = cambc.me()

        report_dead(not me.is_alive())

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
                if clear_camp(target):
                    self.index += 1
                    if mark_cleared(target):
                        self.targets = compute_targets()
                        self.index = 0

        # No targets left: recall home
        if self.index >= len(self.targets):
            if not game_map.spawn_region(Team.ALLY).is_set(me.position()):
                me.recall()