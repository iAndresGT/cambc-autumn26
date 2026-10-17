"""Vendetta: high-mobility melee attacker with dash, target clearing and capture."""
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

def log(*args):
    pass  # Targets are logged only by Ryth (same plan for all three).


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
    pos = me.position()
    current_dist = field.get(pos)

    if current_dist >= 65535:
        return False

    # 1. Option: Walk only
    walk_dir = field.next_move_from(pos)
    best_action = None
    best_score = current_dist

    if walk_dir is not None:
        walk_score = field.get(pos + walk_dir)
        if walk_score < best_score:
            best_score = walk_score
            best_action = ("WALK", walk_dir)

    # 2. Options: Dash only & Dash + Walk
    dash_ability = None
    for ability in me.abilities():
        if ability.is_dash() and ability.is_ready():
            dash_ability = ability
            break

    if dash_ability is not None:
        dash_obstacles = (game_map.walls() | game_map.altars()
                          | game_map.spawn_region(Team.ENEMY)
                          | cambc.vision.champion_tiles()
                          | cambc.vision.camp_tiles())
        dash_obstacles.set(pos, False)

        legal_dash_landings = dash_obstacles.reachable_tiles(pos, 2) & ~blocked
        legal_dash_landings.set(pos, False)

        for landing in legal_dash_landings.positions():
            landing_dist = field.get(landing)
            if landing_dist >= 65535:
                continue

            # Dash only
            if landing_dist < best_score:
                best_score = landing_dist
                best_action = ("DASH_ONLY", landing)

            # Dash + Walk
            if landing_dist > 0:
                walk_after = field.next_move_from(landing)
                if walk_after is not None:
                    combo_score = field.get(landing + walk_after)
                    if combo_score < best_score:
                        best_score = combo_score
                        best_action = ("DASH_AND_WALK", landing, walk_after)

    # 3. Execution (never raise: newly revealed units can make a planned tile illegal)
    if best_action is None:
        return False

    action_type = best_action[0]
    try:
        if action_type == "WALK":
            return safe_move(me, best_action[1])
        elif action_type == "DASH_ONLY":
            return dash_ability.use(best_action[1])
        elif action_type == "DASH_AND_WALK":
            landing, walk_after = best_action[1], best_action[2]
            if dash_ability.use(landing):
                # Vision changed after the dash: skip the walk if the tile is now taken.
                safe_move(me, walk_after)
                return True
            return False
    except Exception:
        return False

    return False

class Vendetta:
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

        # Buy 5 Strength shards at spawn once, then never buy or recall again
        if at_home and not self.bought_emblem and me.gold_count() >= 150:
            try:
                me.buy(cambc.ItemType.POWER_SHARD_OF_STRENGTH, 5)
                self.bought_emblem = True
            except Exception:
                pass

        # At home, (re)compute targets
        if at_home and (self.targets is None or self.index >= len(self.targets)):
            self.targets = compute_targets()
            self.index = 0

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if helper.save_gems(current_node):
            return

        # Milestone recall: recall to base once when 150g is reached to buy emblem
        milestones = cambc.shared_memory[MILESTONES_BYTE]
        vendetta_done = bool(milestones & (1 << SQUAD.index(cambc.ChampionType.VENDETTA)))
        if vendetta_done and not self.bought_emblem and not at_home:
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