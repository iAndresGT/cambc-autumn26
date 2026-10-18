"""Coordinated camp clearing and capture shared by all champion bots.

The squad follows ONE plan kept in the 8 shared bytes (see bots/common.py):

  * TARGET_ID   camp the squad is fighting now (NONE = the leader must pick one).
  * PLAN_SEQ    +1 every time TARGET_ID is published.
  * CAPTURE_ID  cleared camp waiting to be captured, CAPTURER the elected champion.

Only the leader (lowest-index alive, synced champion) runs pick_next_target and
writes TARGET_ID; everybody else just reads it. Bots run one after another within
a round, so check-then-write on these bytes is safe: whoever sees an event first
writes it.

Every bot keeps a SquadState (its own view of the plan: last cleared node, respawn
times, whether it is synced...). Only the leader's copy is used for planning.
"""
import cambc
from cambc import game_map

import bots.helper as helper
from bots.common import (
    SQUAD, NONE, CAPTURE_PRIORITY, full_mask, log, my_index, safe_move,
    ARRIVED_BYTE, DEAD_BYTE, MILESTONES_BYTE, UNSYNC_BYTE,
    TARGET_ID_BYTE, CAPTURE_ID_BYTE,
    get_capturer, set_capturer, get_plan_seq, bump_plan_seq, is_away, set_away, away_mask,
    REPLAN_REQUEST_BIT, REPLANNED_BIT, near_enemy_base,
    _set_flag, MEM, touch, vmemo, walk_blocked, dash_blocked, visible_tiles, enemy_champions,
    distance_field, fresh_field, free_step,
)
from drafting import lookup_codec

CT = cambc.ChampionType
Team = cambc.Team

START_FIGHT_THRESHOLD = 0.0  # damage / camp_health - camp_damage / health >= this to start fight
RETREAT_FRACTION = 0.3        # retreat when health < this * max_health and a camp is awake
# Cassi and Issac die together: retreat earlier so one cannot be killed while the other looks healthy.
RETREAT_FRACTIONS = {CT.CASSI: 0.5, CT.ISSAC: 0.5}
FUEL_RESERVE = 2_000_000      # attack_goals() stops spending fuel below this (rest is kept for the turn)
CAPTURE_STALE = 20            # a pending capture older than this yields to the loot of a newer kill
CAPTURE_TIMEOUT = 60          # rounds a (camp, capturer) pair may stay pending before it is dropped
RESPAWN_GRACE = 2             # rounds in "Respawning" without a reward before the capture is dropped
IDLE_RECALL_TURNS = 4         # turns without a target (and nothing to capture) before recalling home
REPLAN_COOLDOWN = 50          # rounds an abandoned (re-planned) camp is not picked again
REPLAN_FAR_DIST = 20          # after a chase, re-plan when the target camp is farther than this
MILESTONE_GOLD = 150
DEBUG_STATUS = False          # True: log a status line every 25 rounds (shared memory, health...)

# Slots to cast, in the order of the optimal rotation.
ABILITY_ORDER = {
    CT.RYTH: (0, 1),      # T1: 1xFocus + stun, T2: attack reset
    CT.TAVI: (1, 0),      # T1: 2.2xFocus + stun, T2: attack reset
    CT.VENDETTA: (0,),    # attack reset only
    CT.STELLAR: (0, 1),
    CT.CASSI: (0, 1),     # damage first; stun when slot 0 is on cooldown or she walked
    CT.ISSAC: (0,),       # attack reset only
}

# Champions that use their dash to travel (walking, fighting approach, capturing, retreating).
DASHERS = (CT.VENDETTA, CT.ISSAC)

# Aggro bias for camp hits
AGGRO_BIAS = {
    CT.RYTH: 0.25,
    CT.VENDETTA: 0.0,
}


# ---------------------------------------------------------------- shared memory

def report_dead(dead):
    _set_flag(DEAD_BYTE, dead)
    if dead:
        _set_flag(ARRIVED_BYTE, False)
        set_away(False)         # a dead champion never leaves a stale AWAY bit


def ensure_init():
    """Shared memory starts zeroed: put the "none" markers in until the first plan exists."""
    mem = MEM
    if get_plan_seq() == 0:  # PLAN_SEQ is never 0 once a target has been published
        for byte in (TARGET_ID_BYTE, CAPTURE_ID_BYTE):
            if mem[byte] != NONE:
                mem[byte] = NONE
        if get_capturer() != NONE:      # a zeroed byte decodes as Ryth, not as "none"
            set_capturer(NONE)


# ------------------------------------------------------------------ camp tables

_camp_index = None   # (labels, coords) in lookup-table order: the camp index is the position


def _camps():
    global _camp_index
    if _camp_index is None:
        tables = lookup_codec.load()
        if not tables:
            return None
        labels = tables.camp_labels()
        coords = [tuple(tables.camp(label)["coords"]) for label in labels]
        _camp_index = (labels, coords)
    return _camp_index


def camp_position(index):
    """Spawn position (Vec2) of camp number `index`, or None."""
    camps = _camps()
    if camps is None or index >= len(camps[1]):
        return None
    x, y = camps[1][index]
    return cambc.Vec2(x, y)


def camp_label(index):
    camps = _camps()
    if camps is None or index >= len(camps[0]):
        return None
    return camps[0][index]


_base_labels = None   # labels of the camps within ENEMY_BASE_RADIUS of the enemy spawn (static)


def camps_near_enemy_base():
    """Set of camp labels close to the enemy spawn region."""
    global _base_labels
    camps = _camps()
    if camps is None:
        return set()
    if _base_labels is None:
        _base_labels = {label for label, (x, y) in zip(camps[0], camps[1])
                        if near_enemy_base(cambc.Vec2(x, y))}
    return _base_labels


def _camp_stats(target):
    """Lookup-table record ({"health", "damage", ...}) of the camp at `target`."""
    tables = lookup_codec.load()
    camps = _camps()
    if not tables or camps is None:
        return None
    key = (target.x, target.y)
    if key not in camps[1]:
        return None
    return tables.camp(camps[0][camps[1].index(key)])


# ------------------------------------------------------------------- grid & state

_engaged = set()        # targets whose fight already started (do not stop mid-fight)
_engaged_absent = {}    # target key -> dead|away mask when the fight was engaged
_saw_alive = set()      # targets for which live monsters were seen since they were published
_cleared_latch = {}     # target key -> round it was first seen cleared (bug 8)
_goal_cache = {}        # (x, y, range, champion) -> [goals, pending ring tiles] (bug 5)
_retreating = False     # this champion is walking away from a camp to recall


def tiles_around(position, radius):
    tiles = cambc.Bitboard()
    tiles.draw_chebyshev(position, radius)
    return tiles


_groups = {}            # (x, y) -> CampGroup (static map data; building one costs ~60k fuel)


def camp_group(target):
    """The camp group that spawns at `target` (cached: it never changes)."""
    key = (target.x, target.y)
    group = _groups.get(key)
    if group is None:
        group = _groups[key] = game_map.camp(target).camp_group()
    return group


def live_camps(target):
    """Visible, alive monsters of the camp group that spawns at `target`.

    Memoized until the champion acts (touch): it is read many times per turn. The
    group's own camp handles are used, so no Camp object has to be rebuilt from the
    visible tiles. The returned list is shared: do not mutate it.
    """
    key = (target.x, target.y)
    return vmemo(("live", key), lambda: _live_camps(target, key))


def _live_camps(target, key):
    alive = []
    for camp in camp_group(target).camps():
        try:
            if camp.is_visible() and camp.health() > 0:
                camp.position()  # must still be readable: a camp killed or hidden
                alive.append(camp)  # this very turn raises "no visible entity"
        except Exception:
            continue
    if alive:
        _saw_alive.add(key)
    return alive


def _danger_key(camp):
    """Sort key: most dangerous first (strength x max health), harmless clusters last.

    max_health (not the current one) keeps the order stable while the camp is being
    hit, so the whole squad does not swap targets mid-fight. Ties: the weakest first
    (it dies soonest), then position, so every champion picks the same one.
    """
    pos = camp.position()
    return (-camp.strength() * camp.max_health(), -camp.strength(), camp.health(), pos.x, pos.y)


def by_danger(camps):
    """`camps` ordered by danger (see _danger_key)."""
    return sorted(camps, key=_danger_key)


def focused_camp(target):
    if target is None:
        return None
    key = (target.x, target.y)
    return vmemo(("focus", key), lambda: _focused_camp(target))


def _focused_camp(target):
    camps = live_camps(target)
    if not camps:
        return None
    return by_danger(camps)[0]


def is_cleared(target, trust_latch=False):
    """True when no monster of the group at `target` is left.

    The cleared state is latched per target: it needs every spawn tile visible
    once, then holds until the group may have respawned (a wall or a bush hiding
    one tile cannot make it flip back). trust_latch: the caller stands on a spawn
    tile, so skip the visibility test.
    """
    key = (target.x, target.y)
    result = vmemo(("clr", key, trust_latch), lambda: _is_cleared(target, key, trust_latch))
    return result


_group_static = {}      # camp key -> (spawn tiles, max respawn timer)


def _is_cleared(target, key, trust_latch):
    group = camp_group(target)
    if live_camps(target):
        _cleared_latch.pop(key, None)
        return False
    static = _group_static.get(key)
    if static is None:                  # per camp group, never changes
        static = _group_static[key] = (group.spawn_tiles(), group.max_respawn_timer())
    now = cambc.round_number()
    if trust_latch or (static[0] & ~visible_tiles()).is_empty():
        _cleared_latch.setdefault(key, now)
    since = _cleared_latch.get(key)
    return since is not None and now < since + static[1] + 10


def blocked_tiles(target):
    # Terrain + visible units. Live camps also count as blocked.
    blocked = walk_blocked()        # fresh Bitboard, own tile already free
    focus = focused_camp(target)
    if focus is not None:
        blocked.set(focus.position(), True)
    elif target is not None and not is_cleared(target):
        blocked.set(target, True)
    blocked.set(cambc.me().position(), False)
    return blocked


def attack_goals(camp_pos, me):
    """Tiles around `camp_pos` from which this champion really sees (and can hit) it.

    Built from the champion's own hypothetical vision and cached. The work is
    spread over several turns when fuel runs short; until it is finished the
    verified tiles found so far are returned (or the whole ring when none yet).
    """
    key = (camp_pos.x, camp_pos.y, me.attack_range(), me.champion_name())
    entry = _goal_cache.get(key)
    if entry is None:
        ring = tiles_around(camp_pos, me.attack_range()) & ~game_map.walls()
        entry = _goal_cache[key] = [cambc.Bitboard(), ring.positions()]
    goals, pending = entry
    while pending and cambc.fuel_remaining() > FUEL_RESERVE:
        tile = pending.pop()
        try:
            if me.visible_tiles_from(tile).is_set(camp_pos):
                goals.set(tile, True)
        except Exception:
            continue
    if pending and goals.is_empty():
        return tiles_around(camp_pos, me.attack_range())
    return goals.copy()


def approach_goals(aim_pos, me, blocked):
    """Free tiles to walk to in order to attack `aim_pos` (line of sight checked)."""
    goals = attack_goals(aim_pos, me) & ~blocked
    if goals.is_empty():  # nothing verified is reachable: better walk close than stand still
        goals = tiles_around(aim_pos, me.attack_range()) & ~blocked
    return goals


def has_arrived(target):
    me = cambc.me()
    if is_cleared(target):
        return True
    focus = focused_camp(target)
    if focus is None:
        pos = me.position()
        if pos == target or pos.chebyshev_distance(target) > me.attack_range():
            return False
        return attack_goals(target, me).is_set(pos)
    return me.attack_tiles().is_set(focus.position())


# -------------------------------------------------------------------- squad plan

def _alive_mask():
    return full_mask() & ~MEM[DEAD_BYTE] & ~away_mask()


def _synced_mask():
    return full_mask() & ~MEM[UNSYNC_BYTE]


def leader_index():
    """Lowest-index alive synced champion (any alive one if none is synced)."""
    alive = _alive_mask()
    for pool in (alive & _synced_mask(), alive):
        for i in range(len(SQUAD)):
            if pool & (1 << i):
                return i
    return NONE


def squad_ready(target):
    """True when the champions ready next to `target` can start the fight.

    Everyone alive being in position always starts the fight (when at least two
    are alive). Otherwise the damage / health of only the ready champions is
    recalculated and compared against the camp, like camp_scores(): start when
        damage / camp_health - camp_damage / health >= threshold.
    Once started, the fight is not interrupted if the value later drops.
    """
    key = (target.x, target.y)
    full = full_mask()
    arrived = MEM[ARRIVED_BYTE] & full
    dead = MEM[DEAD_BYTE] & full
    away = away_mask() & full
    absent = dead | away

    if key in _engaged:
        if _engaged_absent.get(key, absent) == absent:
            return True
        _engaged.discard(key)           # someone left / came back: judge again

    alive_count = bin(full & ~absent).count("1")
    if away == 0 and (arrived | dead) == full and alive_count >= 2:
        _engaged.add(key)
        _engaged_absent[key] = absent
        return True

    ready = arrived & ~absent
    stats = _camp_stats(target)
    if not ready or stats is None:
        return False

    names = [name for i, name in enumerate(SQUAD) if ready & (1 << i)]
    damage, health = helper.damage_and_health(names)
    value = damage / stats["health"] - stats["damage"] / max(health, 1)
    threshold = START_FIGHT_THRESHOLD if alive_count >= 2 else 0.0  # lone survivor: just don't lose
    if value < threshold:
        return False
    _engaged.add(key)
    _engaged_absent[key] = absent
    return True


# ------------------------------------------------------------- reward & capture

_capture_baseline = {}   # target key -> (gold, gems) when the capturer first stood on a spawn tile
_capture_gained = {}     # target key -> True once gold or gems went up while capturing
_respawn_seen = {}       # target key -> first round the group was seen "Respawning" without reward


def designated_capturer(target, allowed):
    """SQUAD index of the champion that should capture `target` among the `allowed` mask.

    Runs once, at the kill (or when the capturer has to be replaced); the result
    is stored in CAPTURER and everybody else only reads it. NONE if nobody is allowed.
    """
    order = [n for n in CAPTURE_PRIORITY if n in SQUAD]
    if not order:
        return NONE

    def pick(name):
        return SQUAD.index(name) if allowed & (1 << SQUAD.index(name)) else NONE

    group = camp_group(target)
    # 1. Pure gem camps: best capturer available
    if group.gold_value() == 0:
        for member in order:
            if pick(member) != NONE:
                return pick(member)
        return NONE

    # 2. Camps with gold: prioritize champions with the fewest completed emblems
    valid_members = [m for m in order if pick(m) != NONE]
    if not valid_members:
        return NONE

    emblem_counts = {m: helper.get_ally_emblems(m) for m in valid_members}
    min_count = min(emblem_counts.values())
    min_candidates = [m for m in valid_members if emblem_counts[m] == min_count]

    # Round-robin among tied candidates based on plan sequence
    start = get_plan_seq() % len(min_candidates)
    elected = min_candidates[start]
    return pick(elected)


def elect_capturer(target, exclude=0, only=None):
    """Capturer for `target`: prefer synced champions, never dead or `exclude`d ones.

    only: optional mask; when given, the capturer is chosen among those squad
    members alone (the ones that were attacking when the camp died).
    """
    alive = _alive_mask() & ~exclude
    if only is not None:
        alive &= only
    allowed = alive & _synced_mask()
    return designated_capturer(target, allowed or alive)


def on_capture_complete(me, target, gold=None, milestones=None):
    """Update milestones after a VERIFIED capture. Never buys anything.

    gold / milestones: values at the start of the turn (a purchase made earlier in
    the same turn must not hide that the 150g milestone was just reached).
    """
    group = camp_group(target)
    name = me.champion_name()
    if group.gold_value() <= 0 or name not in SQUAD:
        return
    gold = me.gold_count() if gold is None else gold
    milestones = MEM[MILESTONES_BYTE] if milestones is None else milestones

    bit = 1 << SQUAD.index(name)
    if not milestones & bit:
        if gold >= MILESTONE_GOLD:
            MEM[MILESTONES_BYTE] |= bit


def _reward_available(target):
    """True while the group at `target` is dead and its reward has not been claimed yet."""
    try:
        return isinstance(camp_group(target).state(), game_map.CampGroupRewardAvailable)
    except Exception:
        return True   # unknown: better to try than to leave the loot


def clear_capture(capture_id):
    """Forget the pending capture (done, abandoned or timed out)."""
    MEM[CAPTURE_ID_BYTE] = NONE
    set_capturer(NONE)
    target = camp_position(capture_id)
    if target is not None:
        key = (target.x, target.y)
        _capture_baseline.pop(key, None)
        _capture_gained.pop(key, None)
        _respawn_seen.pop(key, None)


# ----------------------------------------------------------------------- combat

def _in_range(camps, tiles):
    for camp in camps:
        try:
            if tiles.is_set(camp.position()):
                return camp
        except Exception:  # camp died / left vision after the list was built
            continue
    return None


def _attack(me, camps):
    if not me.can_attack():
        return False
    camp = _in_range(camps, me.attack_tiles())
    if camp is None:
        return False
    try:
        me.attack(camp)
    except Exception as error:
        log("attack failed", error)
        return False
    touch()
    return True


def step_towards(me, blocked, goals, allow_dash=True, key=None):
    """Move one turn's worth towards the nearest of `goals`, dashing when that gets there sooner.

    Champions in DASHERS compare walking, a dash and a dash followed by a walk and
    take the best; everybody else just walks (so does everyone with allow_dash=False:
    a dash spends the turn's cast, which a fighter needs for its spells). Never
    raises (a newly revealed unit can make a planned tile illegal). Returns True if
    the champion moved.
    """
    if not me.can_move():
        return False
    pos = me.position()
    field, reused = distance_field(pos, blocked, goals, key)
    if reused:
        walk_dir = free_step(field, pos, blocked)
        if walk_dir is None:            # units in the way: plan again with the current ones
            field, reused = fresh_field(pos, blocked, goals, key), False
    current_dist = field.get(pos)
    if current_dist >= 65535:
        return False

    # 1. Walk only
    if not reused:
        walk_dir = field.next_move_from(pos)
    best_action = None
    best_score = current_dist
    if walk_dir is not None:
        walk_score = field.get(pos + walk_dir)
        if walk_score < best_score:
            best_score = walk_score
            best_action = ("WALK", walk_dir)

    # 2. Dash only & dash + walk
    dash_ability = None
    if allow_dash and me.champion_name() in DASHERS:
        for ability in me.abilities():
            if ability.is_dash() and ability.is_ready():
                dash_ability = ability
                break

    if dash_ability is not None:
        dash_obstacles = dash_blocked(pos)

        legal_dash_landings = dash_obstacles.reachable_tiles(pos, 2) & ~blocked
        legal_dash_landings.set(pos, False)

        for landing in legal_dash_landings.positions():
            landing_dist = field.get(landing)
            if landing_dist >= 65535:
                continue
            if landing_dist < best_score:
                best_score = landing_dist
                best_action = ("DASH_ONLY", landing)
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
    try:
        if best_action[0] == "WALK":
            return safe_move(me, best_action[1])
        if best_action[0] == "DASH_ONLY":
            used = bool(dash_ability.use(best_action[1]))
            touch()
            return used
        landing, walk_after = best_action[1], best_action[2]
        if dash_ability.use(landing):
            touch()
            # Vision changed after the dash: skip the walk if the tile is now taken.
            safe_move(me, walk_after)
            return True
    except Exception as error:
        log("dash failed", error)
    return False


def _excludes_walking(ability):
    try:
        return bool(ability.info().exclusive_with_movement)
    except Exception:
        return True


def _cast(me, camps, kind="any"):
    """kind: "spell" = only non-reset abilities, "reset" = only attack resets."""
    if not me.can_cast():
        return False
    walked = not me.can_move()
    for slot in ABILITY_ORDER.get(me.champion_name(), ()):
        ability = me.abilities()[slot]
        if not ability.is_ready():
            continue
        is_reset = ability.is_attack_reset()
        if kind == "spell" and is_reset:
            continue
        if kind == "reset" and not is_reset:
            continue
        if walked and _excludes_walking(ability):
            continue
        try:
            if is_reset:
                if me.can_attack():
                    continue
                if ability.use():
                    touch()
                    _attack(me, camps)
                    return True
            else:
                camp = _in_range(camps, ability.valid_tiles())
                if camp is None:
                    continue
                if ability.use(camp.position() if ability.can_target_ground() else camp):
                    touch()
                    return True
        except Exception as error:
            log("cast failed", slot, error)
    return False


def _set_aggro_priority(me):
    bias = AGGRO_BIAS.get(me.champion_name())
    if bias is not None:
        me.set_priority(int(100 * (me.health() / me.max_health() + bias)))


def _fight(me, target):
    camps = live_camps(target)
    if not camps:
        return
    camps = by_danger(camps)
    focus = camps[0]

    # In-combat step: if focus is not in attack range, step closer if possible
    if me.can_move() and not me.attack_tiles().is_set(focus.position()):
        blocked = blocked_tiles(target)
        goals = approach_goals(focus.position(), me, blocked)
        if not goals.is_empty():
            gap = me.position().chebyshev_distance(focus.position())
            step_towards(me, blocked, goals, allow_dash=gap > 4)

    _cast(me, camps, "spell")   # before the attack, while movement is still unspent
    if is_cleared(target):
        return
    if _attack(me, camps) and is_cleared(target):
        return                  # killing blow: the caller reports it this turn
    _cast(me, camps, "reset")   # no-op if the spell already used this turn's cast


def _walk_to(me, goals, target):
    """One step towards `goals` (falls back to unblocked-or-not spawn tiles)."""
    blocked = blocked_tiles(target)
    free = goals & ~blocked
    if free.is_empty():
        free = goals
    step_towards(me, blocked, free, key=("wk", target.x, target.y))


# ------------------------------------------------------------------ per-bot state

class SquadState:
    """One champion's view of the shared plan. Owned by each bot (Ryth, Tavi, Vendetta)."""

    def __init__(self):
        self.synced = True            # False after a death / recall until the next PLAN_SEQ change
        self.down = False             # dead or recalling (transition already handled)
        self.rebase = False           # adopt the current PLAN_SEQ silently on the next observation
        self.node = "S"               # lookup label of the last camp cleared (only the leader's is used)
        self.cleared = {}             # label -> round when that camp is alive again
        self.seen_seq = 0             # last PLAN_SEQ observed
        self.target_idx = NONE        # TARGET_ID as last observed
        self.next_pick_round = 0      # leader: do not retry a failed pick before this round
        self.next_replan_round = 0    # leader: do not retry a failed re-plan before this round
        self.idle_turns = 0           # consecutive turns without a target
        self.arrived = False          # in position for TARGET_ID this turn
        self.gold_start = 0           # gold / milestones at the start of this turn (before purchases)
        self.milestones_start = 0
        self.capture_key = None       # (CAPTURE_ID, CAPTURER) as last observed
        self.capture_since = 0
        self.buy_retry_round = 0      # do not retry a failed purchase before this round

    # ------------------------------------------------------------- turn start

    def begin_turn(self, me):
        """Call once per turn right after report_dead() and helper.observe_allies()."""
        global _retreating
        ensure_init()
        alive = me.is_alive()
        recalling = alive and me.is_recalling()
        if not alive or recalling:
            if not self.down:
                self.go_down(dead=not alive)
            self.publish_sync()
            _set_flag(ARRIVED_BYTE, False)
            return
        self.down = False
        if _retreating and game_map.spawn_region(Team.ALLY).is_set(me.position()):
            _retreating = False

        self.gold_start = me.gold_count()
        self.milestones_start = MEM[MILESTONES_BYTE]
        self.observe_plan()
        self.check_capture_roles()
        self.track_capture(me)
        self.publish_sync()
        self.leader_pick()

        # ARRIVED is not an event: recompute it every turn (bug 4).
        arrived = False
        tid = MEM[TARGET_ID_BYTE]
        target = camp_position(tid) if tid != NONE else None
        if (target is not None and not self.on_capture_duty()
                and not _retreating and not helper.is_saving() and not is_away()):
            try:
                arrived = has_arrived(target)
            except Exception as error:
                log("has_arrived failed", error)
        self.arrived = arrived
        _set_flag(ARRIVED_BYTE, arrived)
        if DEBUG_STATUS and cambc.round_number() % 25 == 0:
            mem = MEM
            log("status pos", me.position(), "hp", me.health(), "/", me.max_health(), "mem", list(mem),
                "arrived", arrived, "retreat", _retreating, "synced", self.synced, "node", self.node)

    def publish_sync(self):
        _set_flag(UNSYNC_BYTE, not self.synced)

    def go_down(self, dead):
        """Death or recall: the plan this bot holds is stale (bug 9)."""
        global _retreating
        self.down = True
        self.synced = False
        self.rebase = True
        self.node = "S"                 # a recalled / respawned champion stands at the spawn
        self.target_idx = NONE
        _engaged.clear()
        _cleared_latch.clear()
        touch()
        if dead:
            _retreating = False
        else:
            set_away(True)              # recalling = not part of the camp team (cleared by hunt.rejoin)
        self.publish_sync()

    def start_recall(self, me):
        """Start a recall (the only place that calls me.recall())."""
        try:
            me.recall()
        except Exception as error:
            log("recall failed", error)
            return False
        log("recall started at", me.position(), "health", me.health())
        self.go_down(dead=False)
        return True

    # ------------------------------------------------------------- observing

    def observe_plan(self):
        """React to TARGET_ID / PLAN_SEQ changes written by whoever saw them first."""
        mem = MEM
        seq, tid = get_plan_seq(), mem[TARGET_ID_BYTE]
        changed = False
        if self.rebase:
            self.rebase = False
            self.seen_seq = seq
        elif seq != self.seen_seq:
            changed = True
            self.seen_seq = seq
            self.synced = True
            _engaged.clear()

        prev = self.target_idx
        if prev != NONE and (tid == NONE or changed):
            if changed and tid != NONE and mem[ARRIVED_BYTE] & REPLANNED_BIT:
                pass                         # re-plan: the previous camp was abandoned, not killed
            else:
                self._record_kill(prev)      # the previous camp is over: we move on from it
        if changed and tid != NONE:
            target = camp_position(tid)
            if target is not None:           # a fresh fight: forget what we knew about it
                _cleared_latch.pop((target.x, target.y), None)
                touch()
                _saw_alive.discard((target.x, target.y))
        self.target_idx = tid
        if tid != NONE:
            self.idle_turns = 0

    def _record_kill(self, index):
        label, target = camp_label(index), camp_position(index)
        if label is None or target is None:
            return
        self.node = label
        self.cleared[label] = helper.respawn_round(target)

    def check_capture_roles(self):
        """Every bot, every turn: keep CAPTURER alive (bug 2) and drop captures that never end."""
        mem = MEM
        cid = mem[CAPTURE_ID_BYTE]
        if cid == NONE:
            self.capture_key = None
            return
        capturer = get_capturer()
        key = (cid, capturer)
        if key != self.capture_key:
            self.capture_key = key
            self.capture_since = cambc.round_number()
        target = camp_position(cid)
        if target is None:
            clear_capture(cid)
        elif capturer >= len(SQUAD) or mem[DEAD_BYTE] & (1 << capturer) or is_away(capturer):
            new = elect_capturer(target)
            if new != NONE:
                set_capturer(new)
                log("capturer replaced by", new)
        elif cambc.round_number() - self.capture_since > CAPTURE_TIMEOUT:
            log("capture timed out", cid, "capturer", capturer, "flags", mem[DEAD_BYTE], "round", cambc.round_number())
            clear_capture(cid)

    def track_capture(self, me):
        """Capturer on a spawn tile: remember the bag at arrival and whether a reward came in."""
        if not self.on_capture_duty():
            return
        target = camp_position(MEM[CAPTURE_ID_BYTE])
        if target is None:
            return
        if not camp_group(target).spawn_tiles().is_set(me.position()):
            return
        key = (target.x, target.y)
        gold, gems = me.gold_count(), me.gem_count()
        base = _capture_baseline.setdefault(key, (gold, gems))
        if gold > base[0] or gems > base[1]:
            _capture_gained[key] = True

    def on_capture_duty(self):
        mem = MEM
        return mem[CAPTURE_ID_BYTE] != NONE and get_capturer() == my_index()

    # ---------------------------------------------------------------- leader

    def leader_pick(self):
        """Leader only: choose the next camp when TARGET_ID is free (or a re-plan was requested) and publish it."""
        mem = MEM
        replan = mem[TARGET_ID_BYTE] != NONE and bool(mem[ARRIVED_BYTE] & REPLAN_REQUEST_BIT)
        if mem[TARGET_ID_BYTE] != NONE and not replan:
            return                              # (checked first: electing the leader is the costly part)
        if leader_index() != my_index():
            return
        if not replan and cambc.round_number() < self.next_pick_round:
            return
        if replan and cambc.round_number() < self.next_replan_round:
            mem[ARRIVED_BYTE] &= ~REPLAN_REQUEST_BIT & 0xFF     # failed recently: do not retry yet
            return
        tables = lookup_codec.load()
        camps = _camps()
        if not tables or camps is None:
            return
        excluded = helper.unavailable(self.cleared)
        pending = mem[CAPTURE_ID_BYTE]
        if pending != NONE and camp_label(pending) is not None:
            excluded = excluded | {camp_label(pending)}

        node = self.node
        old_label = None
        if replan:
            # Drop the current camp (cooldown, NOT a kill) and pick the one closest to where the
            # leader stands, never within ENEMY_BASE_RADIUS of the enemy spawn.
            old_label = camp_label(mem[TARGET_ID_BYTE])
            excluded = excluded | camps_near_enemy_base() | ({old_label} if old_label else set())
            node = self.tribute_node(cambc.me())
        base = camps_near_enemy_base()
        picked = helper.pick_next_target(tables, node, excluded | base)
        if picked is None and not replan:       # nothing else exists: allow them again
            picked = helper.pick_next_target(tables, node, excluded)
        if picked is None:
            if replan:                      # nothing better: keep the current target
                mem[ARRIVED_BYTE] &= ~REPLAN_REQUEST_BIT & 0xFF
                self.next_replan_round = cambc.round_number() + 10
            else:
                self.next_pick_round = cambc.round_number() + 3
            return
        label, coords = picked
        if replan and old_label is not None:
            self.cleared[old_label] = cambc.round_number() + REPLAN_COOLDOWN
        mem[TARGET_ID_BYTE] = camps[0].index(label)
        bump_plan_seq()
        mem[ARRIVED_BYTE] = REPLANNED_BIT if replan else 0
        log("Target" if not replan else "RE-PLAN", label, coords, "from", node, "seq", get_plan_seq())
        self.observe_plan()

    def request_replan(self, sight_pos, force=False):
        """Ask the leader to drop TARGET_ID and pick another camp.

        Only when the target camp or `sight_pos` (where enemies were seen) is within
        ENEMY_BASE_RADIUS of the enemy spawn, unless `force` (a chase took us away from it).
        """
        mem = MEM
        tid = mem[TARGET_ID_BYTE]
        if tid == NONE or mem[ARRIVED_BYTE] & REPLAN_REQUEST_BIT:
            return
        target = camp_position(tid)
        if target is None:
            return
        if not (force or near_enemy_base(target) or (sight_pos is not None and near_enemy_base(sight_pos))):
            return
        mem[ARRIVED_BYTE] |= REPLAN_REQUEST_BIT
        log("replan requested: target", camp_label(tid), "sight", sight_pos)

    # ---------------------------------------------------------------- the turn

    def squad_turn(self, me, move_towards):
        """The camp part of a turn: retreat, capture duty, or walk to and fight TARGET_ID."""
        mem = MEM
        tid = mem[TARGET_ID_BYTE]
        target = camp_position(tid) if tid != NONE else None

        # Back from a recall: spawn tiles only heal at the END of the turn, so stay
        # put once (walking away on arrival leaves the champion wounded).
        if me.health() < me.max_health() and game_map.spawn_region(Team.ALLY).is_set(me.position()):
            return

        retreated = self.maybe_retreat(me, target)
        if retreated:
            return
        if self.on_capture_duty():
            self.capture_step(me)
            return
        if target is None:
            self.idle(me)
            return

        self.idle_turns = 0
        arrived = self.arrived
        if not arrived:
            move_towards(target)
            arrived = has_arrived(target)
            if arrived:
                _set_flag(ARRIVED_BYTE, True)
                self.arrived = True
        if arrived:
            self.clear_camp(me, target, tid)

    def idle(self, me):
        """No target yet (the leader is choosing or nothing is available)."""
        self.idle_turns += 1
        self.step_off_capture(me)
        at_home = game_map.spawn_region(Team.ALLY).is_set(me.position())
        if (self.idle_turns >= IDLE_RECALL_TURNS and not at_home
                and MEM[CAPTURE_ID_BYTE] == NONE):
            self.start_recall(me)

    def step_off_capture(self, me):
        """Only the capturer stays on the spawn tiles (rewards are split among those present)."""
        mem = MEM
        cid = mem[CAPTURE_ID_BYTE]
        if cid == NONE or get_capturer() == my_index() or not me.can_move():
            return
        target = camp_position(cid)
        if target is None:
            return
        spawn_tiles = camp_group(target).spawn_tiles()
        if not spawn_tiles.is_set(me.position()):
            return
        step_off = tiles_around(me.position(), 1) & ~spawn_tiles & ~blocked_tiles(target)
        if not step_off.is_empty():
            safe_move(me, step_off.positions()[0] - me.position())

    def clear_camp(self, me, target, tid):
        """In position at `target`: fight while monsters live, report the kill when they are gone."""
        key = (target.x, target.y)
        if not is_cleared(target):
            _set_aggro_priority(me)
            if squad_ready(target):
                try:
                    _fight(me, target)
                except Exception as error:  # never abort the turn for a stale camp / blocked step
                    log("fight failed", error)
            # A hit that finishes the camp is handled now, same as finding it already dead.
            if not is_cleared(target):
                return

        _engaged.discard(key)
        self.declare_kill(me, target, tid)

    def declare_kill(self, me, target, tid):
        """First bot to see the camp dead: queue the capture and free TARGET_ID for the leader."""
        mem = MEM
        if mem[TARGET_ID_BYTE] == tid:
            # A capture that never completes (an enemy standing on the spawn tiles
            # contests it forever) must not block the loot of the camp just cleared.
            pending = mem[CAPTURE_ID_BYTE]
            if pending != NONE and cambc.round_number() - self.capture_since > CAPTURE_STALE:
                log("stale capture dropped", camp_label(pending), "capturer", get_capturer())
                clear_capture(pending)
            # Capture whenever the reward is lying there. Which champion saw the monsters
            # alive is irrelevant (the one declaring the kill may have arrived late).
            if mem[CAPTURE_ID_BYTE] == NONE and _reward_available(target):
                # The last champion to act decides, among the ones that were in
                # position attacking (ARRIVED is still the fight's state: TARGET_ID
                # is only cleared below). This bot is one of them.
                attackers = (mem[ARRIVED_BYTE] | (1 << my_index())) & full_mask()
                capturer = elect_capturer(target, only=attackers)
                if capturer != NONE:
                    mem[CAPTURE_ID_BYTE] = tid
                    set_capturer(capturer)
            mem[TARGET_ID_BYTE] = NONE
            mem[ARRIVED_BYTE] = 0
            self.arrived = False
            log("cleared", camp_label(tid), "capturer", get_capturer())
            self.observe_plan()
            self.leader_pick()
        if self.on_capture_duty():
            self.capture_step(me)
        else:
            self.step_off_capture(me)

    # --------------------------------------------------------------- capturing

    def capture_step(self, me):
        """Capturer: stand on a spawn tile of CAPTURE_ID until the reward is verified."""
        mem = MEM
        cid = mem[CAPTURE_ID_BYTE]
        target = camp_position(cid)
        if target is None:
            clear_capture(cid)
            return
        key = (target.x, target.y)
        group = camp_group(target)
        on_spawn = group.spawn_tiles().is_set(me.position())

        # Monsters back (respawned, or the camp was never really dead): nothing to capture.
        if on_spawn:
            gone = not is_cleared(target, trust_latch=True)
        else:
            gone = bool(live_camps(target))
        if gone:
            log("capture abandoned", camp_label(cid))
            clear_capture(cid)
            return

        if not on_spawn:
            if me.can_move():
                _walk_to(me, group.spawn_tiles(), target)
            return

        self.track_capture(me)
        self.break_contest(me, group)
        try:
            respawning = isinstance(group.state(), game_map.CampGroupRespawning)
        except Exception:
            respawning = False
        if not respawning:
            return                              # still counting down: keep standing here

        if _capture_gained.get(key):            # the reward really arrived: it was our capture
            log("captured", camp_label(cid))
            on_capture_complete(me, target, self.gold_start, self.milestones_start)
            clear_capture(cid)
        else:
            first = _respawn_seen.setdefault(key, cambc.round_number())
            if cambc.round_number() >= first + RESPAWN_GRACE:
                log("not our capture", camp_label(cid))   # enemy took it / on its timer: no side effects
                clear_capture(cid)

    def break_contest(self, me, group):
        """An enemy champion on the spawn tiles resets the capture timer: hit it while we wait."""
        if not me.can_attack():
            return
        spawn_tiles = group.spawn_tiles()
        tiles = me.attack_tiles()
        best = None
        for enemy in enemy_champions():
            try:
                if not enemy.is_alive():
                    continue
                pos = enemy.position()
                if spawn_tiles.is_set(pos) and tiles.is_set(pos):
                    if best is None or enemy.health() < best.health():
                        best = enemy
            except Exception:
                continue
        if best is not None:
            try:
                me.attack(best)
            except Exception as error:
                log("contest attack failed", error)

    def hand_over_capture(self):
        """A champion that must leave gives the capturer role to someone else. False if nobody can."""
        mem = MEM
        target = camp_position(mem[CAPTURE_ID_BYTE])
        if target is None:
            return True
        new = elect_capturer(target, exclude=1 << my_index())
        if new == NONE or new == my_index():
            return False
        set_capturer(new)
        return True

    # ----------------------------------------------------------------- retreat

    def maybe_retreat(self, me, target):
        """Low health next to an awake camp: walk out of its range, then recall (bug 12).

        Returns True when the turn was spent retreating.
        """
        global _retreating
        camps = live_camps(target) if target is not None else []
        fraction = RETREAT_FRACTIONS.get(me.champion_name(), RETREAT_FRACTION)
        low = me.health() < fraction * me.max_health()
        if not _retreating:
            if not (low and camps):
                return False
            if self.on_capture_duty() and not self.hand_over_capture():
                return False                    # nobody else could capture: stay
            _retreating = True
            set_away(True)                      # leaving: the team stops waiting for us
            log("retreating at health", me.health(), "/", me.max_health(), "round", cambc.round_number(),
                "at", me.position(), "camps", len(camps))
        elif self.on_capture_duty():
            self.hand_over_capture()

        _set_flag(ARRIVED_BYTE, False)          # not in position any more: re-evaluate the squad ratio
        self.arrived = False

        danger = cambc.Bitboard()
        for camp in camps:
            try:
                danger |= tiles_around(camp.position(), camp.attack_range() + 1)
            except Exception:
                continue
        pos = me.position()
        if not danger.is_set(pos):
            # Out of reach. Damage cancels a recall, so only start it here.
            if me.gem_count() > 0 and target is not None:
                label = camp_label(MEM[TARGET_ID_BYTE])
                if label is not None and helper.save_gems(label, force=True):
                    return True                 # a near altar: tribute before leaving
            self.start_recall(me)
            return True

        if me.can_move():
            blocked = blocked_tiles(target)
            goals = visible_tiles() & ~danger & ~blocked
            if not goals.is_empty() and step_towards(me, blocked, goals):
                return True
        return False                            # cornered: fight on

    # ------------------------------------------------------------------ tributes

    def save_gems(self, me):
        """helper.save_gems() that never takes the capturer away from its camp.

        The capturer postpones tributing until the capture is over; one already on
        its way to an altar passes the role to someone else (or gives the trip up
        when nobody can take it). Returns True when the champion is busy saving.
        """
        if self.on_capture_duty() and not me.is_submitting_gems():
            if not helper.is_saving():
                return False                    # capture first, a tribute can wait
            if not self.hand_over_capture():
                helper.cancel_saving()
                return False
        if (not helper.is_saving() and me.gem_count() <= helper.GEM_THRESHOLD
                and not me.is_submitting_gems()):
            return False                        # nothing worth a tribute: skip the node search
        return helper.save_gems(self.tribute_node(me))

    def tribute_node(self, me):
        """Lookup node closest to where the champion actually is ("S" at the spawn).

        The tribute score uses the stored distance from a node to its nearest altar,
        so it must describe the champion's position: self.node is the last camp
        cleared, which can be on the other side of the map from a champion that is
        still walking out of the spawn after a recall.
        """
        if game_map.spawn_region(Team.ALLY).is_set(me.position()):
            return "S"
        camps = _camps()
        if camps is None:
            return self.node
        pos = me.position()
        best, best_dist = self.node, 10 ** 9
        for label, (x, y) in zip(camps[0], camps[1]):
            dist = max(abs(pos.x - x), abs(pos.y - y))
            if dist < best_dist:
                best, best_dist = label, dist
        return best

    # ----------------------------------------------------------------- purchases

    def try_buy(self, me, item, count=5):
        """Buy once it is affordable. True if bought; on failure retry only after 20 rounds."""
        now = cambc.round_number()
        if now < self.buy_retry_round:
            return False
        try:
            if me.can_buy(item, count):
                me.buy(item, count)
                return True
        except Exception as error:
            log("buy failed", error)
        self.buy_retry_round = now + 20
        return False

    def is_capturer(self):
        """True while this champion holds the capturer role (it must not recall)."""
        return self.on_capture_duty()

    def is_in_danger(self, me):
        """True if any live camp or enemy champion can currently attack this champion."""
        pos = me.position()
        for enemy in enemy_champions():
            try:
                if enemy.is_alive() and enemy.attack_tiles().is_set(pos):
                    return True
            except Exception:
                continue
        for camp in cambc.vision.camps():
            try:
                if camp.health() > 0 and camp.position().chebyshev_distance(pos) <= 3:
                    return True
            except Exception:
                continue
        return False
