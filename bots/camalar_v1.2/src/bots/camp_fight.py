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
import bots.abilities as plan
import bots.prof as prof
from bots import roster
from bots import dashmap
from bots.common import (
    SQUAD, NONE, CAPTURE_PRIORITY, full_mask, log, my_index, safe_move,
    ARRIVED_BYTE, DEAD_BYTE, MILESTONES_BYTE, UNSYNC_BYTE,
    TARGET_ID_BYTE, CAPTURE_ID_BYTE,
    get_capturer, set_capturer, get_plan_seq, bump_plan_seq, is_away, set_away, away_mask,
    REPLAN_REQUEST_BIT, REPLANNED_BIT, near_enemy_base,
    _set_flag, MEM, touch, vmemo, walk_blocked, dash_blocked, visible_tiles, enemy_champions, ally_champions,
    distance_field, fresh_field, free_step, all_camps, camp_static,
    in_strike, get_dash_idx, set_dash_idx, strike_possible, strike_active, MAX_STRIKE_CAMPS,
    other_group_mask, dasher_mask,
)
from drafting import lookup_codec

CT = cambc.ChampionType
Team = cambc.Team

START_RATIO = 1.0             # (damage*health)/(camp_damage*camp_health) to START a fight (same as the old 'value >= 0')
AWAKE_RATIO = 0.55            # bar once the camp is awake: backing off then costs more than fighting on
APPROACH_START = 4            # asleep camp: allies in sight this close to it count as joining the fight
APPROACH_FIGHT = 9            # awake camp: allies in sight this close count (they are walking in)
FINISH_TURNS = 5              # an awake camp the squad kills within this many rounds is finished whatever the ratio
FINISH_MARGIN = 0.85          # a wounded champion stays while the squad kills the camp in this share of its own survival time
WAIT_RELAX_PER_TURN = 0.02    # the start bar drops this much per round spent waiting for the rest of the squad
WAIT_MIN_RATIO = 0.75         # ...but never below this
WAIT_REPLAN_TURNS = 30        # waiting this long without being able to start: ask the leader for another camp
RETREAT_FRACTION = 0.3        # retreat when health < this * max_health and a camp is awake
# Cassi and Issac die together: retreat earlier so one cannot be killed while the other looks healthy.
RETREAT_FRACTIONS = roster.retreat_fractions()
FUEL_RESERVE = 2_000_000      # attack_goals() stops spending fuel below this (rest is kept for the turn)
CAPTURE_STALE = 20            # a pending capture older than this yields to the loot of a newer kill
CAPTURE_TIMEOUT = 60          # rounds a (camp, capturer) pair may stay pending before it is dropped
RESPAWN_GRACE = 2             # rounds in "Respawning" without a reward before the capture is dropped
IDLE_RECALL_TURNS = 4         # turns without a target (and nothing to capture) before recalling home
REPLAN_COOLDOWN = 50          # rounds an abandoned (re-planned) camp is not picked again
REPLAN_SIGHT_DIST = 12        # enemies seen near their base re-plan the target only if it is this close to them
REPLAN_FAR_DIST = 20          # after a chase, re-plan when the target camp is farther than this
MILESTONE_GOLD = 150
STRIKE_GATHER_RADIUS = 5      # strikers wait at the crossing until the others are this close
STRIKE_GATHER_TURNS = 10      # ...for at most this many rounds
STRIKE_WAIT_REPLAN = 70       # a striker in position waits this long for the rest before dropping the target
STRIKE_LAUNCH_MARGIN = 0.8    # launch when island rate (x ISLAND_BIAS) beats this share of what the dashers add to the main squad
STRIKE_KEEP_MARGIN = 0.6      # a running strike continues while it beats this share (leaving is cheaper to keep than to restart)
STRIKE_PIT = 1                # the pit melee stands this close; monsters hit the nearest body
STRIKE_HOLD_MIN = 2           # everyone else stays at least this far, so the pit stays strictly nearest
STRIKE_HOLD_MAX = 4           # ...and at most this far, so the strike is still one group
STRIKE_SWAP = 0.10            # a melee this far behind the healthiest one gives the pit up
STRIKE_FORM_WAIT = 35         # rounds spent next to an island camp without a safe open, then drop it
STRIKE_HOT_WAIT = 12          # rounds to stay out of an island camp the group is not ready to fight
STRIKE_CAPTURE_WAIT = 18      # rounds a cleared island may wait for its capturer before the group moves on
DEBUG_STATUS = False          # True: log a status line every 25 rounds (shared memory, health...)

# Both slots of every champion; kinds are filtered by plan.is_fight_spell / the reset check.
ABILITY_ORDER = {ct: (0, 1) for ct in roster.SPECS}

# Champions that use their dash to travel (walking, fighting approach, capturing, retreating).
DASHERS = roster.dashers()

# Aggro bias for camp hits
AGGRO_BIAS = roster.aggro_biases()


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

# ---------------------------------------------------------------- threat zone

STALL_TURNS = 5          # turns spent under fire / backing off before asking for a re-plan
STANDOFF_TURNS = 4       # turns to stay out of an awake camp's reach after backing off
NODE_STALE_DIST = 10     # self.node farther than this from us is stale: plan from where we are
ENEMY_RECALL_PAD = 3     # START a recall only this far outside an enemy's attack range
ENEMY_CANCEL_PAD = 2     # CANCEL a running recall when an enemy gets this close (smaller than the
                         # start pad on purpose: no start/cancel flapping)
AWAKE_ROUNDS = 3         # a group counts as awake this many rounds after the last damage seen
                         # (engine: it sleeps after 2 quiet turns, +1 margin)

_awake_until = {}        # group id -> last round the group counts as awake
_camp_hp = {}            # camp spawn key -> last health seen
_group_ids = {}          # camp spawn key -> group id (static, cached: building a group is costly)
_camps_round = -1
_last_hp = None


def _gid(camp, spawn=None):
    if spawn is None:
        spawn = camp.spawn_position()
    key = (spawn.x, spawn.y)
    gid = _group_ids.get(key)
    if gid is None:
        # camp_group() costs ~50k fuel: pay it once per GROUP, not once per camp
        group = camp.camp_group()
        gid = int(group)
        try:
            for member in group.camps():
                s = member.spawn_position()
                _group_ids[(s.x, s.y)] = gid
        except Exception:
            pass
        _group_ids[key] = gid
    return key, gid


def awake_threats():
    """((spawn position, attack range, strength), ...) of living, damaging, AWAKE monsters in sight.

    Nothing awake (the usual case while walking) costs no per-camp API call at all.
    """
    def build():
        rnd = cambc.round_number()
        if not any(until >= rnd for until in _awake_until.values()):
            return ()
        out = []
        for camp in all_camps():
            try:
                key, strength, reach, spawn = camp_static(camp)
                if strength <= 0 or _awake_until.get(_gid(camp, spawn)[1], -1) < rnd or camp.health() <= 0:
                    continue
                out.append((spawn, reach, strength))
            except Exception:
                continue
        return tuple(out)
    return vmemo("awake_threats", build)


def mark_awake(camp):
    """We just hit this monster: its whole group is awake now."""
    try:
        _awake_until[_gid(camp)[1]] = cambc.round_number() + AWAKE_ROUNDS
    except Exception:
        pass


def camp_awake(camp):
    """True while the monster's group is awake. Unknown counts as awake (be careful)."""
    try:
        return _awake_until.get(_gid(camp)[1], -1) >= cambc.round_number()
    except Exception:
        return True


def observe_camps(me):
    """Once per round: a visible monster whose health dropped was hit, so its group is awake.

    Also: if our own health dropped and no enemy champion is in sight, the monsters whose
    range covers us are awake (covers damage we did not see being dealt).
    """
    global _camps_round, _last_hp
    rnd = cambc.round_number()
    if _camps_round == rnd:
        return
    _camps_round = rnd
    camps = all_camps()
    for camp in camps:
        try:
            spawn = camp.spawn_position()
            key, gid = _gid(camp, spawn)
            hp = camp.health()
            prev = _camp_hp.get(key)
            if (prev is None and hp < camp.max_health()) or (prev is not None and hp < prev):
                _awake_until[gid] = rnd + AWAKE_ROUNDS
            _camp_hp[key] = hp
        except Exception:
            continue
    hp = me.health()
    if _last_hp is not None and hp < _last_hp and not enemy_champions():
        pos = me.position()
        for camp in camps:
            try:
                key, strength, reach, spawn = camp_static(camp)
                if strength > 0 and spawn.chebyshev_distance(pos) <= reach:
                    mark_awake(camp)
            except Exception:
                continue
    _last_hp = hp


def camp_danger_zone(pad=1):
    """Tiles an AWAKE, damaging visible monster can hit (attack range + pad).

    Sleeping monsters are ignored. Shared Bitboard (memoized per vision): copy() before mutating.
    """
    def build():
        zone = cambc.Bitboard()
        for spawn, reach, strength in awake_threats():
            zone |= tiles_around(spawn, reach + pad)
        return zone
    return vmemo(("campzone", pad), build)


def recall_threat_zone():
    """Awake-monster danger + visible enemy champions' reach. A recall started here gets cancelled."""
    def build():
        zone = camp_danger_zone().copy()
        for enemy in enemy_champions():
            try:
                if enemy.is_alive():
                    zone |= tiles_around(enemy.position(), enemy.attack_range() + ENEMY_RECALL_PAD)
            except Exception:
                continue
        return zone
    return vmemo("threatzone", build)


def go_safe(me):
    """One step (walk, or dash for DASHERS) towards the nearest visible tile outside the
    threat zone. True if the champion moved. False = already safe, cannot move or cornered."""
    zone = recall_threat_zone()
    if not zone.is_set(me.position()) or not me.can_move():
        return False
    blocked = walk_blocked(me)
    goals = visible_tiles() & ~zone & ~blocked
    if goals.is_empty():
        return False
    return step_towards(me, blocked, goals)

TRIBUTE_ENEMY_REACH = 5   # enemy champions this close (Chebyshev) are assumed able to hit a tributing champion


def incoming_damage(pos):
    """Estimated damage per round at `pos`: awake monsters whose range covers it, plus
    visible enemy champions within TRIBUTE_ENEMY_REACH. Sleeping monsters count for nothing."""
    def build():
        total = 0.0
        for spawn, reach, strength in awake_threats():
            if spawn.chebyshev_distance(pos) <= reach:
                total += strength
        for enemy in enemy_champions():
            try:
                if enemy.is_alive() and enemy.position().chebyshev_distance(pos) <= TRIBUTE_ENEMY_REACH:
                    total += helper._strength_of(enemy.champion_name(), enemy.strength(), enemy.focus())
            except Exception:
                continue
        return total
    return vmemo(("incoming", pos.x, pos.y), build)


def tribute_lethal(me, rounds):
    """True when the damage expected here over `rounds` rounds would kill the champion (and drop its gems)."""
    return incoming_damage(me.position()) * rounds >= me.health()


helper.set_tribute_guards(tribute_lethal, recall_threat_zone)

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


def _danger_pad(camps):
    """Tiles adjacent to a damaging monster: anyone standing here can be the nearest body."""
    danger = cambc.Bitboard()
    for camp in camps:
        try:
            if camp_static(camp)[1] <= 0:
                continue
            danger |= tiles_around(camp.position(), STRIKE_PIT)
        except Exception:
            continue
    return danger


def formation_goals(me, aim, blocked, camps=()):
    """Tiles this striker should stand on. Non-strikers use the plain attack ring.

    The pit melee takes the attack tiles. Everyone else stays off the tiles next to any
    damaging monster, so the pit is the nearest body and the camp's damage stays on them.
    """
    goals = approach_goals(aim, me, blocked)
    if not in_strike():
        return goals
    try:
        role = strike_role(me)
    except Exception:
        return goals
    if role == "tank":
        return goals
    danger = _danger_pad(camps)
    outer = (tiles_around(aim, STRIKE_HOLD_MAX) & ~tiles_around(aim, STRIKE_PIT)
             & ~blocked & ~danger)
    if role == "ranged":
        attack = goals & ~danger & ~tiles_around(aim, STRIKE_PIT)
        if not attack.is_empty():
            return attack
        return outer if not outer.is_empty() else goals
    if not outer.is_empty():
        return outer
    fallback = goals & ~danger
    return fallback if not fallback.is_empty() else goals


def approach_step(target):
    """One step of the camp approach. Strikers walk to their formation slot and only the pit dashes in."""
    me = cambc.me()
    if not me.can_move():
        return False
    focus = focused_camp(target)
    aim = focus.position() if focus is not None else target
    blocked = blocked_tiles(target)
    goals = formation_goals(me, aim, blocked, live_camps(target))
    if goals.is_empty():
        return False
    dash = True
    if in_strike():
        try:
            dash = strike_role(me) == "tank"
        except Exception:
            dash = False
    return step_towards(me, blocked, goals, allow_dash=dash, key=("mv", aim.x, aim.y))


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


def plan_idx():
    """Camp index this champion works on: the strike target for a striker, else TARGET_ID."""
    return get_dash_idx() if in_strike() else MEM[TARGET_ID_BYTE]


def leader_index():
    """Lowest-index alive synced champion (any alive one if none is synced)."""
    alive = _alive_mask()
    for pool in (alive & _synced_mask(), alive):
        for i in range(len(SQUAD)):
            if pool & (1 << i):
                return i
    return NONE


_wait_since = {}        # target key -> (first round the ready champions could not start, plan seq)


_gsize = {}


def _group_size(target):
    """Monsters in the group at `target` (static)."""
    key = (target.x, target.y)
    n = _gsize.get(key)
    if n is None:
        n = _gsize[key] = len(camp_group(target).camps())
    return n


def _camp_now(target, stats, key):
    """(health, damage, awake) of the group to compare against.

    Once the camp is awake (or the fight is on) the monsters still ALIVE are used, so a
    half-dead camp is not judged as if it were full health. Before that: design stats.
    """
    camps = live_camps(target)
    hp = dmg = 0.0
    awake = False
    for camp in camps:
        try:
            strength = camp_static(camp)[1]
            hp += camp.health() * (1.0 if strength > 0 else 0.9)   # gem clusters weigh 0.9, as in the draft
            dmg += strength
            awake = awake or camp_awake(camp)
        except Exception:
            continue
    if camps and (awake or key in _engaged):
        return max(hp, 1.0), dmg, awake
    return stats["health"], stats["damage"], awake


def _live_health():
    """{champion type: current health} of this champion and the allies in sight (memoized per vision)."""
    def build():
        out = {}
        me = cambc.me()
        out[me.champion_name()] = me.health()
        for ch in ally_champions():
            try:
                out[ch.champion_name()] = ch.health()
            except Exception:
                continue
        return out
    return vmemo("livehp", build)


def _present_mask(target, absent, radius, force_bit=0):
    """Squad members that count as part of the fight at `target`.

    Those in position (ARRIVED) plus every ally in sight that stands within `radius` of the
    camp: they are walking in, so the squad must not judge itself by the first arrivals alone
    (that made the early ones back off, then the next ones, and nobody ever fought).
    The capturer of another camp is not counted.
    """
    full = full_mask()
    mask = (MEM[ARRIVED_BYTE] & full & ~absent) | force_bit
    focus = focused_camp(target)
    center = focus.position() if focus is not None else target
    skip = absent
    if MEM[CAPTURE_ID_BYTE] != NONE:
        capturer = get_capturer()
        if capturer != NONE:
            skip |= 1 << capturer
    for ch in [cambc.me()] + list(ally_champions()):
        try:
            name = ch.champion_name()
            if name not in SQUAD:
                continue
            bit = 1 << SQUAD.index(name)
            if (bit & skip) or (mask & bit):
                continue
            if ch.is_alive() and ch.position().chebyshev_distance(center) <= radius:
                mask |= bit
        except Exception:
            continue
    return mask & full


def _fight_ratio(target, key, absent, force_bit=0):
    """(ratio, awake, camp_hp, damage) of the squad members present at `target`, or None."""
    stats = _camp_stats(target)
    if stats is None:
        return None
    camp_hp, camp_dmg, awake = _camp_now(target, stats, key)
    radius = APPROACH_FIGHT if (awake or key in _engaged) else APPROACH_START
    ready = _present_mask(target, absent, radius, force_bit)
    if not ready:
        return None
    names = [name for i, name in enumerate(SQUAD) if ready & (1 << i)]
    summary = helper.squad_summary(names, live=_live_health())
    damage, health, incoming = summary.evaluate(camp_hp, camp_dmg, _group_size(target))
    return (damage * health) / max(incoming * camp_hp, 1e-6), awake, camp_hp, damage


def camp_finishable(me, target, camps):
    """True when the squad kills the live monsters before THIS champion would go down.

    A wounded champion that is about to win the fight must not leave it: the camp heals
    when left alone and the whole attack would be wasted.
    """
    try:
        hp = sum(c.health() for c in camps)
        absent = (MEM[DEAD_BYTE] | away_mask()) & full_mask()
        mask = _present_mask(target, absent, APPROACH_FIGHT, 1 << my_index())
        names = [name for i, name in enumerate(SQUAD) if mask & (1 << i)]
        damage = helper.squad_summary(names, live=_live_health()).dps
        if damage <= 0:
            return False
        pos = me.position()
        incoming = 0.0
        for c in camps:
            _, strength, reach, spawn = camp_static(c)
            if strength > 0 and camp_awake(c) and spawn.chebyshev_distance(pos) <= reach:
                incoming += strength
        if incoming <= 0:
            return True
        return hp / damage <= FINISH_MARGIN * me.health() / incoming
    except Exception:
        return False


def _striker_bodies():
    """{squad index: (pos, health fraction, strength, ranged)} of this champion and visible strikers."""
    bodies = {}

    def add(ch, idx):
        if not (dasher_mask() & (1 << idx)):
            return
        spec = roster.spec(ch.champion_name())
        bodies[idx] = (ch.position(), ch.health() / max(ch.max_health(), 1.0),
                       ch.strength(), spec.role == "ranged")

    me = cambc.me()
    add(me, my_index())
    for ch in ally_champions():
        try:
            if not ch.is_alive():
                continue
            name = ch.champion_name()
            if name not in SQUAD:
                continue
            add(ch, SQUAD.index(name))
        except Exception:
            continue
    return bodies


def _living_strikers(absent):
    return dasher_mask() & full_mask() & ~absent


def _pit_index(bodies, living):
    """Squad index of the melee who should stand in the pit, or None when the strike is all ranged.

    The healthiest melees (within STRIKE_SWAP of the best fraction) are eligible; the hardest
    hitter among them takes the pit so the damage is in melee while it is still safe.
    """
    best_frac = None
    melees = []
    for idx, (_pos, frac, strength, ranged) in bodies.items():
        if ranged or not (living & (1 << idx)):
            continue
        melees.append((frac, strength, idx))
        if best_frac is None or frac > best_frac:
            best_frac = frac
    if not melees:
        return None
    band = [item for item in melees if item[0] >= best_frac - STRIKE_SWAP]
    band.sort(key=lambda item: (-item[1], item[2]))
    return band[0][2]


def strike_role(me=None):
    """'tank' (the pit), 'off' (melee waiting one tile behind) or 'ranged'."""
    me = cambc.me() if me is None else me
    if roster.spec(me.champion_name()).role == "ranged":
        return "ranged"
    absent = (MEM[DEAD_BYTE] | away_mask()) & full_mask()
    pit = _pit_index(_striker_bodies(), _living_strikers(absent))
    return "tank" if pit is None or pit == my_index() else "off"


def _strike_capturer(target):
    """Who stands on the cleared island. Vesper's gold bonus wins; otherwise the lowest index."""
    best = None

    def consider(idx, pos, name):
        nonlocal best
        if not (dasher_mask() & (1 << idx)):
            return
        if pos.chebyshev_distance(target) > 8:
            return
        key = (0 if roster.spec(name).gold_capture else 1, idx)
        if best is None or key < best[0]:
            best = (key, idx)

    me = cambc.me()
    consider(my_index(), me.position(), me.champion_name())
    for ch in ally_champions():
        try:
            if not ch.is_alive():
                continue
            name = ch.champion_name()
            if name not in SQUAD:
                continue
            consider(SQUAD.index(name), ch.position(), name)
        except Exception:
            continue
    return my_index() if best is None else best[1]


def _spawn_occupied(target):
    """An ally is standing on the cleared camp's spawn tiles (the capture is in progress)."""
    try:
        spawn = camp_group(target).spawn_tiles()
    except Exception:
        return False
    if spawn.is_set(cambc.me().position()):
        return True
    for ch in ally_champions():
        try:
            if ch.is_alive() and spawn.is_set(ch.position()):
                return True
        except Exception:
            continue
    return False


def _healthier_striker(me):
    """Another striker close by is clearly healthier: they can take the pit, so do not recall."""
    if not in_strike():
        return False
    mine = me.health() / max(me.max_health(), 1.0)
    for _idx, (pos, frac, _strength, _ranged) in _striker_bodies().items():
        if pos == me.position():
            continue
        if me.position().chebyshev_distance(pos) > STRIKE_HOLD_MAX + 2:
            continue
        if frac >= mine + 0.05:
            return True
    return False


def _present_can_hit(bodies, present, target):
    """Someone already with the camp can reach a live monster. The focus is often buried in the pack."""
    spots = []
    for camp in live_camps(target):
        try:
            spots.append(camp.position())
        except Exception:
            continue
    if not spots:
        return False
    for idx in present:
        pos, _frac, _strength, ranged = bodies[idx]
        reach = 3 if ranged else 1
        for spot in spots:
            if pos.chebyshev_distance(spot) <= reach:
                return True
    return False


def _strike_grouped(target, absent):
    """Every living striker is in sight and next to this camp."""
    living = _living_strikers(absent)
    if not living:
        return False
    bodies = _striker_bodies()
    for idx in range(len(SQUAD)):
        if not (living & (1 << idx)):
            continue
        if idx not in bodies or bodies[idx][0].chebyshev_distance(target) > 8:
            return False
    return True


def _strike_leader(absent):
    """Lowest-index living striker. Only that one drops an island, so two bots cannot
    each advance the target in the same round and skip a camp."""
    living = _living_strikers(absent)
    for idx in range(len(SQUAD)):
        if living & (1 << idx):
            return idx == my_index()
    return False


def _strike_can_open(target, key, absent, allow_missing=False, need_hit=True):
    """True when the strikers at the camp win the pit fight.

    Allies still walking in do not count. Opening on a padded ratio is how the first
    body wakes the camp and dies before the others arrive. allow_missing: after a long
    wait, a striker who is still out of sight is left out of the ratio instead of
    blocking the camp forever. need_hit: someone must already be in range; without it
    the ratio alone decides whether to step out of an awake camp.
    """
    focus = focused_camp(target)
    if focus is None:
        return False
    center = focus.position()
    living = _living_strikers(absent)
    if not (living & (1 << my_index())):
        return False
    bodies = _striker_bodies()
    present = []
    for idx in range(len(SQUAD)):
        if not (living & (1 << idx)):
            continue
        if idx not in bodies:
            if not allow_missing:
                return False
            continue
        if bodies[idx][0].chebyshev_distance(center) > 6:
            return False
        present.append(idx)
    if not present:
        return False
    if need_hit and not _present_can_hit(bodies, present, target):
        return False
    pit = _pit_index(bodies, living)
    stats = _camp_stats(target)
    if stats is None:
        return False
    names = [SQUAD[idx] for idx in present]
    pit_name = SQUAD[pit] if pit is not None and pit in present else None
    camp_hp, camp_dmg, _awake = _camp_now(target, stats, key)
    summary = helper.squad_summary(names, live=_live_health(), pit=True, pit_name=pit_name)
    damage, health, incoming = summary.evaluate(camp_hp, camp_dmg, _group_size(target))
    if damage <= 0:
        return False
    if camp_hp / damage <= FINISH_TURNS:
        return True
    return (damage * health) / max(incoming * camp_hp, 1e-6) >= helper.STRIKE_WIN


def squad_ready(target):
    """True when the champions at (or walking into) `target` can start (or keep) the fight.

    Everyone alive being in position always starts it (when at least two are alive).
    Otherwise power ratio = (damage * health) / (camp_damage * camp_health) of the present
    champions (their CURRENT health, camp's CURRENT health once awake) must reach a bar:
      * asleep camp: START_RATIO, relaxed by WAIT_RELAX_PER_TURN per round of waiting (to WAIT_MIN_RATIO),
      * awake camp:  AWAKE_RATIO (backing off from an awake camp gains nothing: it heals),
        or nothing at all when the squad kills what is left within FINISH_TURNS.
    """
    key = (target.x, target.y)
    now = cambc.round_number()
    full = full_mask()
    arrived = MEM[ARRIVED_BYTE] & full
    dead = MEM[DEAD_BYTE] & full
    away = away_mask() & full
    absent = dead | away

    if key in _engaged:
        prev = _engaged_absent.get(key, absent)
        if prev == absent or (absent & ~prev) == 0:
            # Same group, or someone joined. A returning striker must not cancel the fight.
            _engaged_absent[key] = absent
            return True
        _engaged.discard(key)           # someone left: judge the ones still here

    if in_strike():
        # Island camps open only in formation, and only when the pit actually wins.
        # "Everyone has arrived" is not enough: that bypass started fights the group loses.
        if _strike_can_open(target, key, absent):
            _engaged.add(key)
            _engaged_absent[key] = absent
            log("strike open", target)
            return True
        return False

    alive_count = bin(full & ~absent).count("1")
    other = other_group_mask()
    if (away & ~other) == 0 and (arrived | dead | other) == full and alive_count >= 2:
        _engaged.add(key)
        _engaged_absent[key] = absent
        return True

    result = _fight_ratio(target, key, absent, 1 << my_index())
    if result is None:
        return False
    ratio, awake, camp_hp, damage = result

    if awake:
        bar = AWAKE_RATIO
        if damage > 0 and camp_hp / damage <= FINISH_TURNS:
            bar = 0.0
    else:
        seq = get_plan_seq()
        entry = _wait_since.get(key)
        if entry is None or entry[1] != seq:
            entry = _wait_since[key] = (now, seq)
        bar = max(WAIT_MIN_RATIO, START_RATIO - WAIT_RELAX_PER_TURN * (now - entry[0]))
    if ratio < bar:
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
        order = sorted(order, key=lambda m: not roster.spec(m).gem_capture)   # Marcella: 2 gold per gem tributed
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

    # Gold bonus champions (Vesper) get a double share of the round robin
    min_candidates = min_candidates + [m for m in min_candidates if roster.spec(m).gold_capture > 0]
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

    return      # the milestone bits were never read; MILESTONES_BYTE bits 0-5 hold the strike target now


def _reward_available(target):
    """True while the group at `target` is dead and its reward has not been claimed yet."""
    try:
        return isinstance(camp_group(target).state(), game_map.CampGroupRewardAvailable)
    except Exception:
        return True   # unknown: better to try than to leave the loot


def clear_capture(capture_id, shared=True):
    """Forget the pending capture (done, abandoned or timed out).

    shared=False: only the per-champion extra capture (see CampFight.local_capture) ends;
    the shared CAPTURE_ID / CAPTURER slot belongs to someone else and stays untouched.
    """
    target = camp_position(capture_id)
    if capture_id != NONE and target is not None:
        try:
            import sys
            caller = sys._getframe(1).f_code.co_name
        except Exception:
            caller = "?"
        log("clear_capture", camp_label(capture_id), "by", caller, "shared" if shared else "local",
            "gained", bool(_capture_gained.get((target.x, target.y))),
            "reward_available", _reward_available(target))
    if shared:
        MEM[CAPTURE_ID_BYTE] = NONE
        set_capturer(NONE)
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
    if roster.spec(me.champion_name()).splash:
        camp = plan.best_splash_target(me, camps) or camp
    try:
        me.attack(camp)
    except Exception as error:
        log("attack failed", error)
        return False
    mark_awake(camp)
    touch()
    return True


_gather = [None, -99]          # [round the current wait began, last round we waited]


def _strike_hold():
    """At a crossing: True = keep waiting so the strikers cross, and then attack, TOGETHER.

    Waits (at most STRIKE_GATHER_TURNS) until every other living, present striker is within
    STRIKE_GATHER_RADIUS of this champion (vision is 8, so they are seen when close).
    """
    now = cambc.round_number()
    if _gather[0] is None or now - _gather[1] > 2:      # a new waiting episode
        _gather[0] = now
    _gather[1] = now
    if now - _gather[0] >= STRIKE_GATHER_TURNS:
        return False
    expected = _alive_mask() & dasher_mask() & ~(1 << my_index())
    if not expected:
        return False
    pos = cambc.me().position()
    close = 0
    for ch in ally_champions():
        try:
            name = ch.champion_name()
            if name in SQUAD and ch.is_alive() and ch.position().chebyshev_distance(pos) <= STRIKE_GATHER_RADIUS:
                close |= 1 << SQUAD.index(name)
        except Exception:
            continue
    return (expected & ~close) != 0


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
    prof.mark("step.pre")
    field, reused = distance_field(pos, blocked, goals, key)
    if reused:
        walk_dir = free_step(field, pos, blocked)
        if walk_dir is None:            # units in the way: plan again with the current ones
            field, reused = fresh_field(pos, blocked, goals, key), False
    prof.mark("step.field")
    current_dist = field.get(pos)
    if current_dist >= 65535:
        return dashmap.bridge_step(me, blocked, goals, key, _strike_hold if in_strike() else None)     # island: dashers cross one-tile holes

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

    prof.mark("step.dash_eval")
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


def _spell_damage(ability):
    """Damage one hit of this spell would deal. A pure stun reports 0."""
    try:
        return max(0.0, float(ability.damage_amount()))
    except Exception:
        return 0.0


def _aoe_radius(ability):
    try:
        radius = float(ability.info().radius)
        if radius > 0:
            return radius
    except Exception:
        pass
    return 1.0


def _best_aoe_camp(ability, camps):
    """(camp, hits) at the in-range tile that covers the most monsters.

    `camps` is in danger order, so a tie stays on the more dangerous monster.
    """
    radius = _aoe_radius(ability)
    try:
        tiles = ability.valid_tiles()
    except Exception:
        return None, 0
    best, best_n = None, 0
    for camp in camps:
        try:
            pos = camp.position()
        except Exception:
            continue
        if not tiles.is_set(pos):
            continue
        n = 0
        for other in camps:
            try:
                if other.position().chebyshev_distance(pos) <= radius:
                    n += 1
            except Exception:
                continue
        if n > best_n:
            best, best_n = camp, n
    return best, best_n


def _spell_options(me, camps, walked):
    """Ready spells that already reach, best damage first.

    ABILITY_ORDER breaks ties, so a bolt wins over an area that hits the same
    amount, and a zero-damage stun is used only when nothing else can hit.
    Attack resets are not included.
    """
    options = []
    for index, slot in enumerate(ABILITY_ORDER.get(me.champion_name(), ())):
        ability = me.abilities()[slot]
        try:
            if not ability.is_ready() or not plan.is_fight_spell(ability):
                continue
        except Exception:
            continue
        exclusive = _excludes_walking(ability)
        if walked and exclusive:
            continue
        try:
            ground_aoe = ability.is_aoe_damage() or (
                ability.can_target_ground() and not ability.can_target_camps()
                and not ability.can_target_enemies())
        except Exception:
            ground_aoe = False
        if ground_aoe:
            camp, hits = _best_aoe_camp(ability, camps)
            if camp is None:
                continue
            score = _spell_damage(ability) * max(hits, 1)
        else:
            try:
                tiles = ability.valid_tiles()
            except Exception:
                continue
            camp = None
            score = 0.0
            stun_only = False
            try:
                stun_only = ability.is_cc() and _spell_damage(ability) <= 0
            except Exception:
                pass
            for c in camps:
                try:
                    if not tiles.is_set(c.position()):
                        continue
                    if stun_only:
                        try:
                            if c.buffs().has_stun():
                                continue
                        except Exception:
                            pass
                    camp = c
                    break
                except Exception:
                    continue
            if camp is None:
                continue
            score = _spell_damage(ability)
            if stun_only:
                try:
                    score = camp.strength() if camp_awake(camp) else 0.0
                except Exception:
                    score = 0.0
        options.append((score, index, ability, camp, exclusive))
    options.sort(key=lambda item: (-item[0], item[1]))
    return [(ability, camp, exclusive) for score, index, ability, camp, exclusive in options]


def _fire(ability, camp):
    try:
        if ability.use(camp.position() if ability.can_target_ground() else camp):
            mark_awake(camp)
            touch()
            return True
    except Exception as error:
        log("cast failed", ability.slot(), error)
    return False


def _cast_before_step(me, camps):
    """Cast when the best spell already reaches and forbids walking.

    True means the step must not happen: walking would cancel that cast.
    A walk-compatible spell is left until after the step.
    """
    if not me.can_cast() or not me.can_move():
        return False
    options = _spell_options(me, camps, walked=False)
    if not options or not options[0][2]:
        return False
    for ability, camp, exclusive in options:
        if exclusive and _fire(ability, camp):
            return True
    return False


def _camp_in_reach(me, camps):
    reach = me.attack_range()
    pos = me.position()
    for camp in camps:
        try:
            if camp.position().chebyshev_distance(pos) <= reach:
                return True
        except Exception:
            continue
    return False


def _about_to_fight(target):
    """True when counting this champion as ready would start the fight, or it has started.

    A spell is not spent on a sleeping camp the squad is still walking toward.
    This does not mark the fight engaged: clear_camp does that once someone is in position.
    """
    key = (target.x, target.y)
    if key in _engaged:
        return True
    full = full_mask()
    absent = (MEM[DEAD_BYTE] | away_mask()) & full
    if in_strike():
        return False                       # a spell before the formation is set wakes the camp early
    if (1 << my_index()) & absent:
        return False
    result = _fight_ratio(target, key, absent, 1 << my_index())
    if result is None:
        return False
    ratio, awake, camp_hp, damage = result
    if awake:
        bar = AWAKE_RATIO
        if damage > 0 and camp_hp / damage <= FINISH_TURNS:
            bar = 0.0
    else:
        now = cambc.round_number()
        entry = _wait_since.get(key)
        waited = 0 if entry is None or entry[1] != get_plan_seq() else now - entry[0]
        bar = max(WAIT_MIN_RATIO, START_RATIO - WAIT_RELAX_PER_TURN * waited)
    return ratio >= bar


def _opener(me, target):
    """Cast a spell that already reaches. True = that cast forbids walking, so do not step.

    A walk-compatible spell is cast and the caller still steps.
    """
    camps = live_camps(target)
    if not camps or not me.can_cast() or not me.can_move():
        return False
    options = _spell_options(me, by_danger(camps), walked=False)
    if not options:
        return False
    try:
        if not _about_to_fight(target):
            return False
    except Exception:
        return False
    for ability, camp, exclusive in options:
        if _fire(ability, camp):
            return exclusive
    return False


def _cast(me, camps, kind="any"):
    """kind: "spell" = only non-reset abilities, "reset" = only attack resets."""
    if not me.can_cast():
        return False
    walked = not me.can_move()
    if kind != "reset":
        for ability, camp, _exclusive in _spell_options(me, camps, walked):
            if _fire(ability, camp):
                return True
        if kind == "spell":
            return False
    for slot in ABILITY_ORDER.get(me.champion_name(), ()):
        ability = me.abilities()[slot]
        if not ability.is_ready() or not ability.is_attack_reset():
            continue
        if walked and _excludes_walking(ability):
            continue
        try:
            if me.can_attack() or not _camp_in_reach(me, camps):
                continue
            if ability.use():
                touch()
                _attack(me, camps)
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
    if roster.spec(me.champion_name()).kill_first:
        camps = plan.kill_first_order(me, camps)
    focus = camps[0]
    try:
        plan.try_support(me, [(c.position(), c.attack_range(), c.strength()) for c in camps],
                         [c.position() for c in camps])
    except Exception as error:
        log("support failed", error)

    # A spell that already reaches and forbids walking is the whole turn: stepping
    # would cancel it. Wolf and elk only hit at range 3, so range 4 is a free cast.
    # Off-melee strikers never step into the pit: that tile is the tank's, and a second
    # body there shares (or steals) the aggro the formation exists to concentrate.
    if in_strike() and strike_role(me) == "off":
        blocked = blocked_tiles(target)
        goals = formation_goals(me, focus.position(), blocked, camps)
        pos = me.position()
        if me.can_move() and not goals.is_empty() and not goals.is_set(pos):
            step_towards(me, blocked, goals, allow_dash=False, key=("form", focus.position().x, focus.position().y))
        _cast(me, camps, "spell")
        if is_cleared(target):
            return
        if _attack(me, camps) and is_cleared(target):
            return
        _cast(me, camps, "reset")
        return

    held = _cast_before_step(me, camps)
    if (not held and in_strike() and strike_role(me) == "ranged" and me.can_move()
            and me.position().chebyshev_distance(focus.position()) <= STRIKE_PIT):
        blocked = blocked_tiles(target)
        goals = formation_goals(me, focus.position(), blocked, camps)
        if not goals.is_empty() and not goals.is_set(me.position()):
            step_towards(me, blocked, goals, allow_dash=False,
                         key=("form", focus.position().x, focus.position().y))
    if not held and me.can_move() and not me.attack_tiles().is_set(focus.position()):
        blocked = blocked_tiles(target)
        goals = (formation_goals(me, focus.position(), blocked, camps) if in_strike()
                 else approach_goals(focus.position(), me, blocked))
        if not goals.is_empty():
            gap = me.position().chebyshev_distance(focus.position())
            # Gap == attack range + 1 is one walk into melee, which keeps the reset
            # for a second auto. Farther than that, a dash is what lands the hit.
            # Only the pit dashes: a ranged dash lands inside the camp and takes the aggro.
            allow_dash = gap > me.attack_range() + 1
            if in_strike() and strike_role(me) != "tank":
                allow_dash = False
            step_towards(me, blocked, goals, allow_dash=allow_dash)

    if not held:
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
        # Second capture slot. Shared memory is full (8 bytes), so a kill declared while the
        # shared slot is busy is captured by the champion that declared it, tracked only here.
        self.local_capture = NONE     # camp index this champion captures on its own
        self.local_since = 0
        self.buy_retry_round = 0      # do not retry a failed purchase before this round
        self.wait_turns = 0           # turns spent under fire / backing off from an awake camp
        self.standoff_until = 0       # until this round: stay out of the awake camp's reach
        self.ready_wait = 0           # rounds spent in position, unable to start, waiting for the rest
        self.was_striker = False      # last group this champion played in (main / strike)
        self.dash_seen = NONE         # strike target as last observed
        self.strike_clear_at = None   # (camp index, round) when this strike target was first seen cleared
        self.hot_wait = 0             # rounds under fire at an island camp the group will not open

    # ------------------------------------------------------------- turn start

    def begin_turn(self, me):
        """Call once per turn right after report_dead() and helper.observe_allies()."""
        global _retreating
        ensure_init()
        alive = me.is_alive()
        if alive:
            observe_camps(me)
        recalling = alive and me.is_recalling()
        if recalling and self.recall_threatened(me):
            try:
                me.cancel_recall()
                recalling = False
                log("recall cancelled: threat at", me.position(), "health", me.health())
            except Exception as error:
                log("cancel_recall failed", error)
        if alive and me.is_submitting_gems() and tribute_lethal(me, max(1, me.remaining_channel_time())):
            try:
                me.cancel_submit_gems()
                helper.cancel_saving()
                log("tribute cancelled: lethal threat at", me.position(), "health", me.health())
            except Exception as error:
                log("cancel_submit_gems failed", error)
            else:
                if not enemy_champions():       # monsters: step out of range now; enemies: hunt_turn decides
                    go_safe(me)
        if not alive or recalling:
            ...                                   # unchanged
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
        prof.mark("bt.pre")
        striker = in_strike()
        if striker != self.was_striker:
            self.switch_group(striker)
        if striker:
            self.observe_strike()
        else:
            self.observe_plan()
        self.check_capture_roles()
        self.track_capture(me)
        self.publish_sync()
        prof.mark("bt.observe")
        if not striker:
            self.leader_pick()
        prof.mark("bt.leader_pick")

        # ARRIVED is not an event: recompute it every turn (bug 4).
        arrived = False
        tid = plan_idx()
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
            self.wait_turns = 0
            self.ready_wait = 0
            self.standoff_until = 0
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
        if self.local_capture != NONE:
            if camp_position(self.local_capture) is None:
                clear_capture(self.local_capture, shared=False)
                self.local_capture = NONE
            elif cambc.round_number() - self.local_since > CAPTURE_TIMEOUT:
                log("local capture timed out", camp_label(self.local_capture), "round", cambc.round_number())
                clear_capture(self.local_capture, shared=False)
                self.local_capture = NONE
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
        cid = self.my_capture()[0]
        if cid == NONE:
            return
        target = camp_position(cid)
        if target is None:
            return
        if not camp_group(target).spawn_tiles().is_set(me.position()):
            return
        key = (target.x, target.y)
        gold, gems = me.gold_count(), me.gem_count()
        base = _capture_baseline.setdefault(key, (gold, gems))
        if gold > base[0] or gems > base[1]:
            _capture_gained[key] = True

    def my_capture(self):
        """(camp index, shared) this champion has to capture now, or (NONE, True)."""
        cid = MEM[CAPTURE_ID_BYTE]
        if cid != NONE and get_capturer() == my_index():
            return cid, True
        if self.local_capture != NONE:
            return self.local_capture, False
        return NONE, True

    def on_capture_duty(self):
        return self.my_capture()[0] != NONE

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

        prof.mark("lp.pre")
        node = self.current_node(cambc.me())
        prof.mark("lp.current_node")
        old_label = None
        if replan:
            # Drop the current camp (cooldown, NOT a kill) and pick the one closest to where the
            # leader stands, never within ENEMY_BASE_RADIUS of the enemy spawn.
            old_label = camp_label(mem[TARGET_ID_BYTE])
            try:
                old_pos = camp_position(mem[TARGET_ID_BYTE])
                if old_pos is not None and _reward_available(old_pos):
                    log("REPLAN with reward available", old_label)
            except Exception:
                pass
            excluded = excluded | camps_near_enemy_base() | ({old_label} if old_label else set())
            node = self.tribute_node(cambc.me())
        base = camps_near_enemy_base()
        prof.mark("lp.base")
        if (not replan and strike_possible() and not strike_active()
                and len(camps[0]) <= MAX_STRIKE_CAMPS):
            # Island worth a dash strike? The dashers leave and the rest keep farming without them.
            isl = helper.strike_value(tables, node, node, excluded | base, excluded | base,
                                      STRIKE_LAUNCH_MARGIN)
            if isl is not None:
                set_dash_idx(camps[0].index(isl))
                log("STRIKE launched", isl, "from", node)
                if in_strike():                 # the leader is a dasher: a main leader picks next
                    return
        picked = helper.pick_next_target(tables, node, excluded | base)
        prof.mark("lp.pick1")
        if picked is None and not replan:       # nothing else exists: allow them again
            picked = helper.pick_next_target(tables, node, excluded)
            prof.mark("lp.pick2")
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
        if in_strike():                 # strikers re-plan their own target, never the squad's
            if force:
                self.abandon_strike(cambc.me())
            return
        mem = MEM
        tid = mem[TARGET_ID_BYTE]
        if tid == NONE or mem[ARRIVED_BYTE] & REPLAN_REQUEST_BIT:
            return
        target = camp_position(tid)
        if target is None:
            return
        if not force:
            # Enemies near their spawn only matter when they are close to OUR camp too: a far camp
            # is not given up because someone strolls around the enemy base (that caused re-plan storms).
            near_sight = (sight_pos is not None and near_enemy_base(sight_pos)
                          and sight_pos.chebyshev_distance(target) <= REPLAN_SIGHT_DIST)
            if not (near_enemy_base(target) or near_sight):
                return
        mem[ARRIVED_BYTE] |= REPLAN_REQUEST_BIT
        log("replan requested: target", camp_label(tid), "sight", sight_pos)

    # ---------------------------------------------------------------- the turn

    def squad_turn(self, me, move_towards):
        """The camp part of a turn: retreat, capture duty, or walk to and fight TARGET_ID."""
        #mem = MEM
        tid = plan_idx()
        target = camp_position(tid) if tid != NONE else None

        # Back from a recall: spawn tiles only heal at the END of the turn, so stay
        # put once (walking away on arrival leaves the champion wounded).
        if me.health() < me.max_health() and game_map.spawn_region(Team.ALLY).is_set(me.position()):
            return

        retreated = self.maybe_retreat(me, target)
        prof.mark("st.maybe_retreat")
        if retreated:
            return
        if self.on_capture_duty():
            self.capture_step(me)
            prof.mark("st.capture_step")
            return
        if target is None:
            self.idle(me)
            return

        self.idle_turns = 0
        if cambc.round_number() < self.standoff_until:      # backed off from an awake camp
            go_safe(me)
            self.wait_turns += 1
            self.check_stalled(me)
            return
        if in_strike():
            self.strike_combat(me, target, tid, move_towards)
            return
        arrived = self.arrived
        if not arrived:
            # Last steps of the approach: the spell is already in range. Cast it
            # before the walk that would make an exclusive spell illegal.
            if not _opener(me, target):
                prof.mark("st.opener")
                move_towards(target)
                prof.mark("st.move_towards")
            arrived = has_arrived(target)
            prof.mark("st.has_arrived")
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
            self.safe_recall(me)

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

    def _drop_island(self, me, tid, why):
        """Leader only. Two strikers abandoning in one round used to skip the next island too."""
        absent = (MEM[DEAD_BYTE] | away_mask()) & full_mask()
        if not _strike_leader(absent):
            return False
        self.ready_wait = 0
        self.hot_wait = 0
        log(why, camp_label(tid))
        self.abandon_strike(me)
        return True

    def strike_combat(self, me, target, tid, move_towards):
        """Island camp: form up, open together, and do not walk into a camp the group will not win."""
        if is_cleared(target):
            self.declare_strike_kill(me, target, tid)
            return
        key = (target.x, target.y)
        absent = (MEM[DEAD_BYTE] | away_mask()) & full_mask()
        # The approach wait and the "this camp is killing us" wait are different clocks.
        # Sharing them made the group replan the instant the first hit woke the camp.
        allow_missing = self.ready_wait >= 18
        if key not in _engaged and _strike_can_open(target, key, absent, allow_missing=allow_missing):
            _engaged.add(key)
            _engaged_absent[key] = absent
            log("strike open", target)
        if key in _engaged:
            self.ready_wait = 0
            self.hot_wait = 0
            self.clear_camp(me, target, tid)
            return

        camps = live_camps(target)
        awake = any(camp_awake(c) for c in camps)
        if (awake and self.under_fire(me, target)
                and not _strike_can_open(target, key, absent, allow_missing=True, need_hit=False)):
            go_safe(me)
            self.hot_wait += 1
            if self.hot_wait >= STRIKE_HOT_WAIT:
                self._drop_island(me, tid, "strike break off")
            return

        grouped = _strike_grouped(target, absent)
        near = me.position().chebyshev_distance(target) <= 8
        if grouped or near:
            self.ready_wait += 1
        else:
            self.ready_wait = 0
        limit = 30 if grouped else 70
        if self.ready_wait >= limit:
            if _strike_can_open(target, key, absent, allow_missing=True):
                _engaged.add(key)
                _engaged_absent[key] = absent
                log("strike open", target)
                self.ready_wait = 0
                self.clear_camp(me, target, tid)
                return
            if not self._drop_island(me, tid, "strike could not form"):
                move_towards(target)
            return
        move_towards(target)

    def clear_camp(self, me, target, tid):
        """In position at `target`: fight while monsters live, report the kill when they are gone."""
        key = (target.x, target.y)
        if not is_cleared(target):
            _set_aggro_priority(me)
            if squad_ready(target):
                self.wait_turns = 0
                self.ready_wait = 0
                try:
                    _fight(me, target)
                except Exception as error:
                    log("fight failed", error)
                prof.mark("st.fight")
            elif self.under_fire(me, target):
                # The squad is not fighting but an awake monster is hitting us: never just stand there.
                self.standoff_until = cambc.round_number() + STANDOFF_TURNS
                _set_flag(ARRIVED_BYTE, False)
                self.arrived = False
                go_safe(me)
                self.wait_turns += 1
                self.check_stalled(me)
                return
            else:
                # In position, camp asleep, squad not strong enough yet: wait, but not forever.
                self.ready_wait += 1
                if self.ready_wait >= (STRIKE_WAIT_REPLAN if in_strike() else WAIT_REPLAN_TURNS):
                    self.ready_wait = 0
                    log("waited too long for the squad at", camp_label(tid))
                    self.request_replan(me.position(), force=True)
            if not is_cleared(target):
                return

        _engaged.discard(key)
        self.declare_kill(me, target, tid)

    def declare_kill(self, me, target, tid):
        """First bot to see the camp dead: queue the capture and free TARGET_ID for the leader."""
        if in_strike():
            return self.declare_strike_kill(me, target, tid)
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
                else:
                    log("LOOT DROPPED no capturer", camp_label(tid), "attackers", attackers)
            elif mem[CAPTURE_ID_BYTE] != NONE:
                # Shared slot busy: this champion captures the new camp on its own (second slot).
                if (_reward_available(target) and self.local_capture == NONE
                        and get_capturer() != my_index()):
                    self.local_capture = tid
                    self.local_since = cambc.round_number()
                    log("local capture", camp_label(tid), "while pending", camp_label(mem[CAPTURE_ID_BYTE]))
                else:
                    log("LOOT DROPPED busy slot", camp_label(tid), "pending", camp_label(mem[CAPTURE_ID_BYTE]),
                        "age", cambc.round_number() - self.capture_since, "local", camp_label(self.local_capture),
                        "reward_available", _reward_available(target))
            else:
                try:
                    state = type(camp_group(target).state()).__name__
                except Exception:
                    state = "?"
                log("LOOT DROPPED state", camp_label(tid), state)
            mem[TARGET_ID_BYTE] = NONE
            mem[ARRIVED_BYTE] = 0
            self.arrived = False
            log("cleared", camp_label(tid), "capturer", get_capturer())
            self.observe_plan()
            self.leader_pick()
        else:
            # TARGET_ID no longer ours (replan / someone else declared first): nothing queued.
            if mem[CAPTURE_ID_BYTE] != tid and _reward_available(target):
                log("LOOT DROPPED target changed", camp_label(tid), "now", camp_label(mem[TARGET_ID_BYTE]),
                    "pending", camp_label(mem[CAPTURE_ID_BYTE]))
        if self.on_capture_duty():
            self.capture_step(me)
        else:
            self.step_off_capture(me)

    # ------------------------------------------------------------------ dash strike

    def switch_group(self, striker):
        """Entering / leaving the strike: forget the other group's plan state."""
        self.was_striker = striker
        self.rebase = True
        self.target_idx = NONE
        self.dash_seen = get_dash_idx() if striker else NONE
        self.arrived = False
        self.wait_turns = self.ready_wait = self.hot_wait = 0
        self.standoff_until = 0
        self.strike_clear_at = None
        _set_flag(ARRIVED_BYTE, False)
        _engaged.clear()
        touch()
        log("GROUP", "strike" if striker else "main", "target", camp_label(self.dash_seen))

    def observe_strike(self):
        """Strike target changed (a dasher cleared it, or abandoned it): the old camp is over."""
        idx = get_dash_idx()
        if idx != self.dash_seen:
            prev = self.dash_seen
            if prev != NONE:
                self._record_kill(prev)
            # The group already waited out the capture before publishing the next camp. A capturer
            # whose island was abandoned drops it and leaves with the others.
            if self.local_capture != NONE and self.local_capture != idx:
                clear_capture(self.local_capture, shared=False)
                self.local_capture = NONE
            self.strike_clear_at = None
            self.wait_turns = self.ready_wait = self.hot_wait = 0
            self.standoff_until = 0
            _engaged.clear()
            target = camp_position(idx) if idx != NONE else None
            if target is not None:
                _cleared_latch.pop((target.x, target.y), None)
                _saw_alive.discard((target.x, target.y))
            touch()
            self.dash_seen = idx
        self.target_idx = idx
        self.idle_turns = 0

    def strike_next(self, me, from_label):
        """Camp index of the next island for the strike, or None: the strike is over (dashers rejoin)."""
        tables = lookup_codec.load()
        camps = _camps()
        if not tables or camps is None:
            return None
        excluded = helper.unavailable(self.cleared) | camps_near_enemy_base() | {from_label}
        pending = MEM[CAPTURE_ID_BYTE]
        if pending != NONE and camp_label(pending) is not None:
            excluded = excluded | {camp_label(pending)}
        main_tid = MEM[TARGET_ID_BYTE]
        main_node = camp_label(main_tid) if main_tid != NONE else from_label
        label = helper.strike_value(tables, from_label, main_node, excluded, excluded, STRIKE_KEEP_MARGIN)
        return None if label is None else camps[0].index(label)

    def declare_strike_kill(self, me, target, tid):
        """Island camp is dead: one striker captures, the others wait, then the group leaves together.

        Publishing the next island here used to send everyone but the capturer ahead, and the
        next camp was fought a body short.
        """
        label = camp_label(tid)
        if label is None or get_dash_idx() != tid:
            return
        now = cambc.round_number()
        if self.strike_clear_at is None or self.strike_clear_at[0] != tid:
            self.strike_clear_at = (tid, now)
            self.cleared[label] = helper.respawn_round(target)
            log("strike down", label)
        if not _reward_available(target):
            self._advance_strike(me, label)
            return
        if now - self.strike_clear_at[1] > STRIKE_CAPTURE_WAIT and not _spawn_occupied(target):
            log("strike capture timeout", label)
            self._advance_strike(me, label)
            return
        if _strike_capturer(target) == my_index():
            if self.local_capture == NONE:
                self.local_capture = tid
                self.local_since = now
                log("strike capture", label)
            self.capture_step(me)
        else:
            self._hold_with_group(me, target)

    def _hold_with_group(self, me, target):
        """Stay next to a cleared island, off its spawn tiles, until the capturer is done."""
        if not me.can_move():
            return
        spawn = camp_group(target).spawn_tiles()
        pos = me.position()
        if spawn.is_set(pos):
            off = tiles_around(pos, 1) & ~spawn & ~walk_blocked(me)
            if not off.is_empty():
                safe_move(me, off.positions()[0] - pos)
            return
        if pos.chebyshev_distance(target) <= STRIKE_HOLD_MAX:
            return
        blocked = walk_blocked(me)
        goals = tiles_around(target, STRIKE_HOLD_MIN) & ~spawn & ~blocked
        if goals.is_empty():
            goals = tiles_around(target, STRIKE_HOLD_MAX) & ~blocked
        if not goals.is_empty():
            step_towards(me, blocked, goals, allow_dash=False, key=("hold", target.x, target.y))

    def _advance_strike(self, me, label):
        """Capture is over (or given up): publish the next island, or end the strike."""
        if camp_label(get_dash_idx()) != label:
            return
        nxt = self.strike_next(me, label)
        set_dash_idx(NONE if nxt is None else nxt)
        _set_flag(ARRIVED_BYTE, False)
        self.arrived = False
        self.strike_clear_at = None
        log("strike cleared", label, "next", camp_label(nxt) if nxt is not None else "none: strike over")
        self.observe_strike()

    def abandon_strike(self, me):
        """Drop the strike target (stalled / chased away): cooldown it and pick another island or end."""
        idx = get_dash_idx()
        label = camp_label(idx)
        if idx == NONE or label is None:
            return
        self.cleared[label] = cambc.round_number() + REPLAN_COOLDOWN
        nxt = self.strike_next(me, label)
        set_dash_idx(NONE if nxt is None else nxt)
        log("strike re-plan", label, "->", camp_label(nxt) if nxt is not None else "over")
        self.observe_strike()

    # --------------------------------------------------------------- capturing

    def end_capture(self, cid, shared):
        label = camp_label(cid) if cid != NONE else None
        # A finished island capture is what releases the rest of the strike to the next camp.
        strike = not shared and label is not None and get_dash_idx() == cid
        clear_capture(cid, shared)
        if not shared:
            self.local_capture = NONE
        if strike:
            self._advance_strike(cambc.me(), label)

    def capture_step(self, me):
        """Capturer: stand on a spawn tile of the camp (CAPTURE_ID, or the local one) until the reward is verified."""
        cid, shared = self.my_capture()
        if cid == NONE:
            return
        target = camp_position(cid)
        if target is None:
            self.end_capture(cid, shared)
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
            self.end_capture(cid, shared)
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
            log("captured", camp_label(cid), "(local)" if not shared else "")
            on_capture_complete(me, target, self.gold_start, self.milestones_start)
            self.end_capture(cid, shared)
        else:
            first = _respawn_seen.setdefault(key, cambc.round_number())
            if cambc.round_number() >= first + RESPAWN_GRACE:
                log("not our capture", camp_label(cid))   # enemy took it / on its timer: no side effects
                self.end_capture(cid, shared)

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
        if self.local_capture != NONE:          # nobody else knows about it: give it up
            log("local capture given up", camp_label(self.local_capture))
            clear_capture(self.local_capture, shared=False)
            self.local_capture = NONE
        if mem[CAPTURE_ID_BYTE] == NONE or get_capturer() != my_index():
            return True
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
        prof.mark("mr.pre")
        camps = live_camps(target) if target is not None else []
        prof.mark("mr.live_camps")
        fraction = RETREAT_FRACTIONS.get(me.champion_name(), RETREAT_FRACTION)
        low = me.health() < fraction * me.max_health()
        awake = any(camp_awake(c) for c in camps) or camp_danger_zone().is_set(me.position())
        prof.mark("mr.awake")
        if not _retreating:
            if not (low and awake):                     # was: low and camps (even sleeping ones)
                return False
            if camps and target is not None and camp_finishable(me, target, camps):
                return False                            # the camp is about to die: stay and finish it
            if _healthier_striker(me):
                return False                            # the pit swaps; recalling would split the strike
            _retreating = True
            set_away(True)                      # leaving: the team stops waiting for us
            log("retreating at health", me.health(), "/", me.max_health(), "round", cambc.round_number(),
                "at", me.position(), "camps", len(camps))
        elif self.on_capture_duty():
            self.hand_over_capture()

        _set_flag(ARRIVED_BYTE, False)          # not in position any more: re-evaluate the squad ratio
        self.arrived = False

        zone = recall_threat_zone()
        pos = me.position()
        if not zone.is_set(pos):
            # Out of reach of every monster / enemy. Damage cancels a recall, so only start it here.
            if me.gem_count() > 0:
                if helper.save_gems(self.tribute_node(me), force=True):
                    return True                 # a near altar: tribute before leaving
            self.start_recall(me)
            return True

        if me.can_move():
            blocked = blocked_tiles(target)
            goals = visible_tiles() & ~zone & ~blocked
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
        if (not helper.is_saving() and me.gem_count() <= helper.gem_hold(me.champion_name())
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
        tables = lookup_codec.load()
        for label, (x, y) in zip(camps[0], camps[1]):
            if tables is not None and tables.is_island(label):
                continue                    # no stored altar distance for island camps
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
        return any(spawn.chebyshev_distance(pos) <= 3 for spawn, reach, strength in awake_threats())

    # ----------------------------------------------------------------- safer recall

    def safe_recall(self, me):
        """Recall only from a tile nothing can hit. If the tile is unsafe, walk to a safe one
        first. True = turn spent (recall started or moved); False = cornered, keep fighting."""
        if not recall_threat_zone().is_set(me.position()):
            return self.start_recall(me)
        return go_safe(me)

    def under_fire(self, me, target):
        """An AWAKE monster of `target`'s group can hit this champion right now."""
        pos = me.position()
        for camp in live_camps(target):
            try:
                _, strength, reach, spawn = camp_static(camp)
                if strength > 0 and camp_awake(camp) and spawn.chebyshev_distance(pos) <= reach:
                    return True
            except Exception:
                continue
        return False

    def check_stalled(self, me):
        """Stuck backing off / under fire for too long: ask the leader to re-plan from where we are."""
        if self.wait_turns >= STALL_TURNS:
            self.wait_turns = 0
            self.request_replan(me.position(), force=True)

    def current_node(self, me):
        """Node to plan from: the last cleared camp if we are still near it, else the node
        nearest to where the champion really is."""
        camps = _camps()
        if camps is not None and self.node in camps[0]:
            x, y = camps[1][camps[0].index(self.node)]
            pos = me.position()
            if max(abs(pos.x - x), abs(pos.y - y)) <= NODE_STALE_DIST:
                return self.node
        return self.tribute_node(me)
    
    def recall_threatened(self, me):
        """A recall is running: True when something will probably interrupt it (damage or stun)."""
        pos = me.position()
        if camp_danger_zone(0).is_set(pos):          # an awake monster can hit us right now
            return True
        for enemy in enemy_champions():
            try:
                if (enemy.is_alive() and enemy.position().chebyshev_distance(pos)
                        <= enemy.attack_range() + ENEMY_CANCEL_PAD):
                    return True
            except Exception:
                continue
        return False