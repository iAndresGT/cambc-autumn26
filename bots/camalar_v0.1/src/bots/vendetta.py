"""Ryth: pathfinding only, towards a list of targets."""
import cambc
import math
import sys
from cambc import game_map
from bots.camp_fight import clear_camp, report_dead

from drafting import lookup_codec

Team = cambc.Team

# Vendetta's stats fed to tables.best_camps_from(node, damage, health).
CHAMPION_DAMAGE = 68.8
CHAMPION_HEALTH = 1200

current_node = "S"     # lookup node we start the next route from (initially the spawn)
cleared_nodes = set()  # camp labels already defeated; never targeted again

def log(*args):
    # flush=True por si la salida se bufferiza y se pierde al terminar el turno
    print("[draft]", *args, flush=True)
    print("[draft-err]", *args, file=sys.stderr, flush=True) 



def tiles_around(position, radius):
    tiles = cambc.Bitboard()
    tiles.draw_chebyshev(position, radius)
    return tiles


def blocked_tiles(target):
    # Terrain + visible units. The target tile (a camp) also counts as blocked.
    blocked = (game_map.walls() | game_map.holes() | game_map.altars()
               | game_map.spawn_region(Team.ENEMY) | cambc.vision.champion_tiles()
               | cambc.vision.camp_tiles() | cambc.vision.teleport_tiles())
    blocked.set(target, True)
    blocked.set(cambc.me().position(), False)
    return blocked


def compute_targets():
    """Next target(s) as a list of positions.

    With the lookup tables: the best camp (not cleared yet, reachable) from
    current_node according to tables.best_camps_from(). Without them: all wolves.
    """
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
    # All wolves for now
    for group in game_map.camp_groups():
        for camp in group.camps():
            if camp.is_wolf():
                wolves.append(camp.spawn_position())
    return wolves


def mark_cleared(target):
    """Make the camp defeated at `target` the current node (lookup tables only).

    Returns True if the tables are in use, so the caller must compute_targets() again.
    """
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


def has_arrived(target):
    # Arrived = within attack range of the target, without standing on its tile.
    me = cambc.me()
    position = me.position()
    return position != target and position.chebyshev_distance(target) <= me.attack_range()

def move_towards(target):
    me = cambc.me()
    if not me.can_move():
        return False

    blocked = blocked_tiles(target)
    goals = tiles_around(target, me.attack_range()) & ~blocked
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
        # Dash cannot cross walls or units, but can cross holes
        dash_obstacles = (game_map.walls() | game_map.altars()
                          | game_map.spawn_region(Team.ENEMY)
                          | cambc.vision.champion_tiles()
                          | cambc.vision.camp_tiles())
        dash_obstacles.set(pos, False)

        # Legal 2-step paths avoiding walls, landing on free non-hole tiles
        legal_dash_landings = dash_obstacles.reachable_tiles(pos, 2) & ~blocked
        legal_dash_landings.set(pos, False)

        for landing in legal_dash_landings.positions():
            landing_dist = field.get(landing)
            if landing_dist >= 65535:
                continue

            # Dash only (only chosen if strictly better than walking)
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

    # 3. Execution
    if best_action is None:
        return False

    action_type = best_action[0]
    if action_type == "WALK":
        return me.move(best_action[1])
    elif action_type == "DASH_ONLY":
        return dash_ability.use(best_action[1])
    elif action_type == "DASH_AND_WALK":
        landing, walk_after = best_action[1], best_action[2]
        if dash_ability.use(landing):
            me.move(walk_after)
            return True
        return False

    return False


def move_towards2(target):
    me = cambc.me()
    if not me.can_move():
        return False

    blocked = blocked_tiles(target)
    goals = tiles_around(target, me.attack_range()) & ~blocked
    if goals.is_empty():
        return False

    field = cambc.DistanceField()
    field.compute(blocked, goals, cambc.Bitboard())
    pos = me.position()

    # Best distance achievable by walking one step.
    walk_dir = field.next_move_from(pos)
    walk_score = field.get(pos) if walk_dir is None else min(
        field.get(p) for p in (tiles_around(pos, 1) & ~blocked).positions()
    )

    # Prefer dash + walk when the combined route is better.
    for ability in me.abilities():
        if ability.is_dash() and ability.is_ready():
            for landing in (ability.valid_tiles() & ~blocked).positions():
                next_tiles = tiles_around(landing, 1) & ~blocked
                if next_tiles.is_empty():
                    continue
                score = min(field.get(p) for p in next_tiles.positions())
                if score < walk_score and ability.use(landing):
                    direction = field.next_move_from(me.position())
                    if direction is not None:
                        me.move(direction)
                    return True

    return walk_dir is not None and me.move(walk_dir)


class Vendetta:
    def __init__(self):
        self.targets = None  # list of positions (Vec2); None = not computed yet
        self.index = 0       # current target

    def play_turn(self):
        me = cambc.me()

        report_dead(not me.is_alive())

        # Let the recall channel run, and skip turns when dead.
        if not me.is_alive() or me.is_recalling():
            return

        at_home = game_map.spawn_region(Team.ALLY).is_set(me.position())

        # At home, (re)compute the targets.
        if at_home and (self.targets is None or self.index >= len(self.targets)):
            self.targets = compute_targets()
            self.index = 0

        if self.targets is None:
            return

        if self.index < len(self.targets):
            target = self.targets[self.index]
 
            # Move first, then check arrival with the updated position.
            if not has_arrived(target):
                move_towards(target)
 
            if has_arrived(target):
                if clear_camp(target):
                    self.index += 1
                    # Lookup tables: the defeated camp is our new node, pick the next target.
                    if mark_cleared(target):
                        self.targets = compute_targets()
                        self.index = 0
 
        # No targets left: recall to go back home.
        if self.index >= len(self.targets):
            if not game_map.spawn_region(Team.ALLY).is_set(me.position()):
                me.recall()