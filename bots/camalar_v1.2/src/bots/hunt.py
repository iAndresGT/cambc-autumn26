"""Enemy hunting: decide fight / retreat from squad-vs-enemy stats, then execute it.

Entry point: hunt_turn(me, st). Returns True when it spent the turn (the caller
must skip the rest of its turn), False when no enemy needs handling.

Decision (assess): Lanchester-style power comparison of the allies near the
fight against the enemies in vision.
    power = (damage per turn) * (total health)
    fight when ally_power / enemy_power >= required_ratio
The required ratio drops when enemies carry gems (prize) and rises when our own
squad carries gems (risk). Once a fight has started the bar is lower, so the squad
does not flip-flop every turn.

Fight (fight_turn): focus one target (lethal first, then fastest to kill, gem
carriers preferred). Cast a damaging stun, otherwise the hit with the most
damage (an area when it outdamages the bolt). A stun that deals nothing is used
only when the swing it denies is larger than that hit, or when no hit is ready.
Then attack and reset. A spell that already reaches and forbids walking is cast
instead of stepping.
Retreat (retreat_turn): stun chasers. A stun that forbids walking is still cast when
one step would not leave their attack range; otherwise run (walk or dash) to
maximise distance from enemies while heading home. Retreat is a persistent mode:
once nothing is visible any more (retreat_no_enemies) the champion tributes, walks
home or recalls, and rejoins the camp team at spawn with full health.

"Away from the camp team" protocol: a champion that leaves to fight or retreat sets
its AWAY bit in shared memory (see bots/common.py) and publishes a hunt zone. Allies
that see an AWAY teammate join. Coming back clears the bit (rejoin()).
"""
import cambc
from cambc import game_map

import bots.helper as helper
import bots.abilities as plan
import bots.prof as prof
from bots import roster
from bots.common import (
    ARRIVED_BYTE, TARGET_ID_BYTE, CAPTURE_ID_BYTE, DEAD_BYTE, get_capturer, NONE, SQUAD, log, safe_move, _set_flag, _is_dead, near_enemy_base,
    is_away, set_away, away_mask, is_away_name, get_zone, set_zone, clear_zone, zone_decode,
    MEM, touch, walk_blocked, dash_blocked, enemy_champions, ally_champions, terrain_blocked, spawn_distance,
    visible_tiles, in_strike,
)
from bots.camp_fight import step_towards, tiles_around, _excludes_walking, camp_position, camp_danger_zone, REPLAN_FAR_DIST

Team = cambc.Team
CT = cambc.ChampionType

ENGAGE_RADIUS = 7        # enemies farther than this are ignored for the fight / retreat decision
ALLY_RADIUS = 10          # allies farther than this from us are not counted as helping
BASE_RATIO = 0.8        # power ratio needed to START a fight
CONTINUE_RATIO = 0.6     # power ratio needed to KEEP fighting
PANIC_HEALTH = 0.25      # own health fraction that forces a retreat
PANIC_FRACTIONS = roster.panic_fractions()   # Cassi / Issac die together: retreat earlier
DANGER_PAD = 2           # tiles added to an enemy's attack range when building its danger zone

JOIN_MIN_HEALTH = 0.5    # joiner must have at least this fraction of max health
JOIN_MAX_GEMS = 30       # joiner must carry fewer gems (a death would give them away)
JOIN_MAX_DIST = 18       # joiner must be within this Chebyshev distance of the zone centre
JOIN_TIMEOUT = 15        # rounds: stop walking to the zone after this long
JOIN_QUIET_TURNS = 2     # on arrival with no enemy for this many turns -> rejoin
FIGHT_CHASE_TURNS = 3    # after losing sight of enemies, chase the last known position this long, then rejoin
REJOIN_HEALTH = 0.5      # below this, go heal (retreat mode) instead of rejoining
RETREAT_REJOIN_HEALTH = 0.6   # a retreating champion at least this healthy rejoins the camp team once the enemy is gone
RETREAT_QUIET_TURNS = 2  # no enemy seen for this many turns -> recall (or walk home if close)
RECALL_MIN_DIST = 5      # if spawn is closer than this (path distance), walk instead of recalling
PARTNER_GRACE = 3        # Cassi / Issac: rounds away before the partner being back makes us rejoin

FIGHT_COMMIT = 3           # rounds a "fight" decision is held
RETREAT_COMMIT = 4         # rounds a "retreat" decision is held
RETREAT_EXIT_MULT = 1.25   # leaving retreat needs ratio >= required * this
BASE_HARD_RADIUS = 8       # do not fight this close to their spawn...
HARD_BASE_OVERRIDE = 2.5   # ...unless the edge is this many times the required ratio
BASE_START_RADIUS = 16     # START a fight this close only with a big edge (continuing is allowed); see start_radius()
NEAR_BASE_START_MULT = 1.6 # ...namely this many times the usual required ratio
DECISION_RESET = 6         # quiet rounds before the decision memory is forgotten
ENEMY_MEMORY = 8           # rounds an out-of-sight unit still counts in the ratio
MEMORY_RADIUS = 12
RANGED_CHASE_TURNS = 1
REJOIN_COOLDOWN = 6        # rounds after a rejoin during which maybe_join is ignored

HELP_RADIUS = 16           # an unseen ally whose last known spot (or the target camp) is this close can still help
ALLY_MEMORY = 40           # rounds an ally's last known spot is trusted
ENEMY_GHOST_WEIGHT = 0.0   # each enemy squad member out of sight counts this much of the average one in sight
GHOST_WEIGHT = 0.85        # unseen reinforcements count a bit less than allies standing next to us
CALL_PATIENCE = 8          # rounds a kiting champion holds its call for help after losing sight of the enemy
KITE_HOME_WEIGHT = 0.2     # kiting: flee towards allies, not towards the spawn
RALLY_WEIGHT = 1.0

_decision = None           # None | "fight" | "retreat"
_decision_round = -99
_enemy_mem = {}            # champion type -> (round seen, _U)
_ally_mem = {}
_no_join_until = 0
_kite = False              # retreating TOWARDS allies with a help call published (not fleeing home)
_decision_allies = 0       # allies counted when the current decision was taken
_ally_pos = {}             # champion type -> (round, Vec2) last seen position of an ally

_last_fight_round = -10  # last round we decided to fight (for hysteresis)

_mode = None             # None | "fight" | "join" | "retreat"  (AWAY with _mode None: camp_fight set it)
_published = False       # this champion wrote HUNT_ZONE and must clear it
_last_enemy_round = -99
_last_enemy_pos = None   # Vec2: centroid of the last enemies seen
_zone_target = None      # Vec2: zone centre latched when joining
_join_round = 0
_arrive_round = None     # round a joiner first stood next to the zone centre
_away_round = 0          # round this champion went away (hunt-owned)
_chased = False          # this hunt followed enemies out of sight (camp is re-planned on rejoin)


# ------------------------------------------------------------------ unit stats

class _U:
    """Snapshot of one champion: damage per turn, health, position, gems."""
    __slots__ = ("ch", "name", "dps", "hp", "pos", "melee", "gems", "stunned", "tributing", "recalling")

    def __init__(self, ch):
        self.ch = ch
        self.name = ch.champion_name()
        focus = ch.focus()
        self.dps = helper._strength_of(self.name, ch.strength(), focus)
        self.hp = helper._health_of(self.name, ch.health(), focus)
        self.pos = ch.position()
        self.melee = ch.attack_range() <= 1
        try:
            self.gems = ch.gem_count()
        except Exception:
            self.gems = 0
        try:
            self.stunned = ch.buffs().has_stun()
        except Exception:
            self.stunned = False
        try:
            self.tributing = ch.is_submitting_gems()
            self.recalling = ch.is_recalling()
        except Exception:
            self.tributing = self.recalling = False


def _snap(chs, near=None, radius=0, skip=None):
    """_U of every living champion in chs; with near: only those within radius of that tile.

    Building a _U costs ~10 API calls, so the cheap position test runs first.
    skip: a champion type to leave out.
    """
    out = []
    for ch in chs:
        try:
            if near is not None and ch.position().chebyshev_distance(near) > radius:
                continue
            if skip is not None and ch.champion_name() == skip:
                continue
            if ch.is_alive():
                out.append(_U(ch))
        except Exception:        # left vision while being read
            continue
    return out


_enemy_spawn = None


def _off_enemy_spawn(chs):
    """Enemy champions that are NOT standing on their own spawn tiles.

    Enemies on their spawn heal to full every turn and can shop, so we never
    fight them there (typical when the two spawns are next to each other).
    """
    global _enemy_spawn
    if _enemy_spawn is None:
        _enemy_spawn = game_map.spawn_region(Team.ENEMY)   # static
    out = []
    for ch in chs:
        try:
            if not _enemy_spawn.is_set(ch.position()):
                out.append(ch)
        except Exception:        # left vision while being read
            continue
    return out


def visible_enemies(me):
    return _snap(_off_enemy_spawn(enemy_champions()), me.position(), ENGAGE_RADIUS)


def all_visible_enemies():
    """Every enemy champion in vision (a bit farther than ENGAGE_RADIUS), spawn campers excluded."""
    return _snap(_off_enemy_spawn(enemy_champions()))


def _remember(store, fresh, pos, vis, rnd):
    """Fresh units plus recently seen ones that are probably still around."""
    for u in fresh:
        store[u.name] = (rnd, u)
    out = []
    for name, (seen, u) in list(store.items()):
        age = rnd - seen
        if age > ENEMY_MEMORY:
            del store[name]
        elif age == 0:
            out.append(u)
        elif not vis.is_set(u.pos) and u.pos.chebyshev_distance(pos) <= MEMORY_RADIUS:
            out.append(u)           # out of sight and not seen leaving: assume still there
    return out


def assessed_enemies(me, seen):
    return _remember(_enemy_mem, seen, me.position(), visible_tiles(), cambc.round_number())


def nearby_allies(me):
    """Allies in vision (or seen in the last few rounds) plus ourselves."""
    pos = me.position()
    mine = _U(me)
    fresh = [mine] + _snap(ally_champions(), pos, ALLY_RADIUS, skip=mine.name)
    out = _remember(_ally_mem, fresh, pos, visible_tiles(), cambc.round_number())
    return [u for u in out if u.name == mine.name or not _is_dead(u.name)]

class _Ghost:
    """An ally we cannot see right now, built from the last stats we read."""
    __slots__ = ("name", "dps", "hp", "pos", "gems")

    def __init__(self, name, dps, hp, pos):
        self.name, self.dps, self.hp, self.pos, self.gems = name, dps, hp, pos, 0


def _note_allies():
    """Remember where every visible ally stands (called once per turn)."""
    rnd = cambc.round_number()
    for ch in ally_champions():
        try:
            _ally_pos[ch.champion_name()] = (rnd, ch.position())
        except Exception:
            continue


def reinforcements(me, allies):
    """Squad members out of sight that can plausibly reach this fight: alive, not away
    (hunting / recalling), not capturing, and last seen (or the camp they work on) within
    HELP_RADIUS. Returned as _Ghost units weighted by GHOST_WEIGHT."""
    rnd = cambc.round_number()
    mine = me.champion_name()
    here = {u.name for u in allies}
    busy = away_mask() | MEM[DEAD_BYTE]
    capturer = get_capturer() if MEM[CAPTURE_ID_BYTE] != NONE else NONE
    tid = MEM[TARGET_ID_BYTE]
    proxy = camp_position(tid) if tid != NONE else None
    pos = me.position()
    out = []
    for i, name in enumerate(SQUAD):
        if name == mine or name in here or i == capturer or busy & (1 << i):
            continue
        seen = helper._last_seen.get(name)
        if seen is None:
            continue
        spot = _ally_pos.get(name)
        where = spot[1] if spot is not None and rnd - spot[0] <= ALLY_MEMORY else proxy
        if where is not None and where.chebyshev_distance(pos) > HELP_RADIUS:
            continue
        strength, focus, health = seen
        out.append(_Ghost(name, GHOST_WEIGHT * helper._strength_of(name, strength, focus),
                          GHOST_WEIGHT * helper._health_of(name, health, focus), where))
    return out


def _ghost_spots(me):
    """Where unseen allies probably are: their last known spots, else the target camp."""
    rnd = cambc.round_number()
    mine = me.champion_name()
    out = []
    for name, (seen, p) in _ally_pos.items():
        if name == mine or rnd - seen > ALLY_MEMORY or _is_dead(name) or is_away_name(name):
            continue
        out.append(p)
    if not out:
        tid = MEM[TARGET_ID_BYTE]
        t = camp_position(tid) if tid != NONE else None
        if t is not None:
            out.append(t)
    return out


# ---------------------- decision

_enemy_n = None


def _enemy_total():
    """Number of champion bodies the enemy drafted (Cassi & Issac are two)."""
    global _enemy_n
    if _enemy_n is None:
        n = 0
        try:
            for pick in cambc.draft.current_draft(Team.ENEMY):
                n += 2 if pick == cambc.ChampionDraft.CASSI_AND_ISSAC else 1
        except Exception:
            n = 0
        _enemy_n = n
    return _enemy_n


def enemy_ghosts(enemies):
    """Enemy squad members that are not in `enemies`: the rest of the squad is usually a few tiles
    behind the one we see (vision is only 8), so count each of them as a share of the average
    one in sight. Judging a fight by the first enemy alone made champions charge a whole squad."""
    missing = _enemy_total() - len(enemies)
    if missing <= 0 or not enemies:
        return []
    dps = sum(u.dps for u in enemies) / len(enemies)
    hp = sum(u.hp for u in enemies) / len(enemies)
    return [_Ghost(None, ENEMY_GHOST_WEIGHT * dps, ENEMY_GHOST_WEIGHT * hp, None)] * missing


def assess(me, enemies, allies):
    """(ratio, required, panic) with no side effects."""
    enemies = list(enemies) + enemy_ghosts(enemies)
    a_dps = sum(u.dps for u in allies)
    a_hp = sum(u.hp for u in allies)
    e_dps = sum(u.dps for u in enemies)
    e_hp = sum(u.hp for u in enemies)

    ratio = (a_dps * a_hp) / max(e_dps * e_hp, 1e-6)
    required = BASE_RATIO
    required -= min(0.30, sum(u.gems for u in enemies) / 150.0)    # prize
    required += min(0.40, sum(u.gems for u in allies) / 100.0)     # what we could lose
    panic = me.health() < PANIC_FRACTIONS.get(me.champion_name(), PANIC_HEALTH) * me.max_health()
    return ratio, required, panic


_start_radius = None


def start_radius():
    """How close to the enemy spawn we refuse to START a fight.

    BASE_START_RADIUS, but never more than half the gap between the two spawns: on a map
    where they are close (swirl: 14 tiles apart) the full radius would cover our own half of
    the map as well and the squad could never fight an enemy that walks up to it.
    """
    global _start_radius
    if _start_radius is None:
        gap = min(spawn_distance(t, Team.ENEMY) for t in game_map.spawn_region(Team.ALLY).positions())
        _start_radius = max(BASE_HARD_RADIUS, min(BASE_START_RADIUS, gap // 2))
    return _start_radius


def decide(me, enemies, allies):
    """(fight?, ratio, required) with hysteresis. Replaces the old assess()."""
    global _decision, _decision_round, _decision_allies
    rnd = cambc.round_number()
    ratio, required, panic = assess(me, enemies, allies)
    n_allies = len(allies)
    pos = me.position()
    hard_base = near_enemy_base(pos, BASE_HARD_RADIUS)
    # Near their spawn a fight is only started with a clear edge (they heal and shop there);
    # on maps where the spawns are close that is most of the map, so a big edge is enough.
    start_ok = (not near_enemy_base(pos, start_radius())
                or ratio >= required * NEAR_BASE_START_MULT)
    held = rnd - _decision_round
    cont = CONTINUE_RATIO + (required - BASE_RATIO)

    if panic or (hard_base and ratio < required * HARD_BASE_OVERRIDE):
        want = "retreat"
    elif _decision == "fight":
        keep = ratio >= cont or (held < FIGHT_COMMIT and ratio >= 0.6)
        want = "fight" if keep else "retreat"
    elif _decision == "retreat":
        # An ally that showed up since we decided to retreat lifts the lock and the extra margin.
        reinforced = n_allies > _decision_allies
        mult = 1.0 if reinforced else RETREAT_EXIT_MULT
        ok = (held >= RETREAT_COMMIT or reinforced) and ratio >= required * mult and start_ok
        want = "fight" if ok else "retreat"
    else:
        want = "fight" if (ratio >= required and start_ok) else "retreat"

    if want != _decision:
        log("DECIDE", want, "ratio %.2f req %.2f panic %s base %s" % (ratio, required, panic, hard_base))
        _decision, _decision_round = want, rnd
        _decision_allies = n_allies
    elif n_allies < _decision_allies:
        _decision_allies = n_allies
    return want == "fight", ratio, required


# ----------------------------------------------------------------------- fight

def _blocked():
    return walk_blocked()


def _burst(me):
    """Damage we can put out this turn: basic attack + ready damage spells."""
    total = me.strength()
    for ab in me.abilities():
        try:
            if ab.is_ready() and (ab.is_damage() or ab.is_aoe_damage() or ab.is_cc()):
                total += ab.damage_amount()
        except Exception:
            continue
    return total


def pick_focus(me, enemies):
    """Lethal now > quickest to kill (hp per enemy dps) > gem carriers."""
    pos = me.position()
    reach = me.attack_range() + (1 if me.attack_range() <= 1 else 0) + 1
    burst = _burst(me)
    pool = [u for u in enemies if u.pos.chebyshev_distance(pos) <= reach] or enemies

    def score(u):
        s = u.hp / (u.dps + 1.0) - 0.5 * u.gems
        if u.hp <= burst:
            s -= 1000
        return s
    return min(pool, key=score)


def _use(ab, target):
    try:
        used = bool(ab.use(target.pos if ab.can_target_ground() else target.ch))
        touch()
        return used
    except Exception as error:
        log("ability failed", error)
        return False


def _in_range(ab, u):
    try:
        return ab.valid_tiles().is_set(u.pos)
    except Exception:
        return False


def _ability_damage(ab):
    try:
        return max(0.0, float(ab.damage_amount()))
    except Exception:
        return 0.0


def _aoe_radius(ab):
    try:
        radius = float(ab.info().radius)
        if radius > 0:
            return radius
    except Exception:
        pass
    return 1.0


def _is_stun(ab):
    """Crowd control, including an area spell whose effect duration is a stun."""
    try:
        if ab.is_cc():
            return True
        if ab.is_aoe_damage():
            return int(ab.info().duration) > 0
    except Exception:
        return False
    return False


def _ready_casts(me, moved):
    out = []
    for ab in me.abilities():
        try:
            if (not ab.is_ready() or ab.is_attack_reset() or ab.is_dash()
                    or ab.is_shield() or ab.is_heal()):
                continue
            if moved and _excludes_walking(ab):
                continue
        except Exception:
            continue
        out.append(ab)
    return out


def _ability_targets(ab, enemies, damage=0.0):
    """Enemies in range for a CC spell.

    Prefer units a stun would actually affect. Damaging stuns (Ren, Tavi, Prism)
    may still hit Marcella or an already-stunned unit when nobody else is in range:
    the damage lands even though the stun does not. Pure stuns never waste the
    cast on her.
    """
    in_range = [u for u in enemies if _in_range(ab, u)]
    if not in_range:
        return []
    preferred = [u for u in in_range if not u.stunned and u.name != CT.MARCELLA]
    if preferred:
        return preferred
    if damage > 0:
        stunned = [u for u in in_range if u.stunned and u.name != CT.MARCELLA]
        marcella = [u for u in in_range if u.name == CT.MARCELLA]
        return stunned + marcella
    return []


def _stun_targets(ab, enemies):
    """Enemies a stun would really affect (Marcella is stun-immune)."""
    return _ability_targets(ab, enemies, damage=0.0)


def _nuke_targets(ab, enemies):
    """Targets for a stun spell that ALSO deals damage (Ren, Tavi, Prism)."""
    return _ability_targets(ab, enemies, damage=_ability_damage(ab))


def _interrupt_targets(ab, enemies):
    """Channelling enemies this spell should break first.

    Stun cancels tribute and recall. Damage cancels recall. Marcella is stun-immune,
    so a pure stun never targets her; a damaging stun still hits her while she recalls.
    """
    damage = _ability_damage(ab)
    out = []
    for u in enemies:
        if not _in_range(ab, u):
            continue
        if u.recalling:
            if u.name == CT.MARCELLA and damage <= 0:
                continue
            out.append(u)
        elif u.tributing and u.name != CT.MARCELLA and not u.stunned:
            out.append(u)
    return out


def _best_aoe_center(ab, enemies, focus=None):
    radius = _aoe_radius(ab)
    best, best_n = None, 0
    for u in enemies:
        if not _in_range(ab, u):
            continue
        n = sum(1 for v in enemies if v.pos.chebyshev_distance(u.pos) <= radius)
        if n > best_n or (n == best_n and n > 0 and u is focus):
            best, best_n = u, n
    return best, best_n


def _spell_choice(me, enemies, focus, moved):
    """(ability, unit) to cast, or None.

    A damaging stun is the cast (it is the nuke). Otherwise the hit with the
    most damage, counting every monster an area would touch. A stun that deals
    nothing replaces that hit only when the swing it denies is larger, and it
    is still cast when no damaging spell is ready.
    """
    abilities = _ready_casts(me, moved)
    # Interrupt a tribute / recall first: it denies the gems or the escape.
    for ab in abilities:
        try:
            if _is_stun(ab) and (ab.can_target_enemies() or ab.can_target_ground()):
                chan = _interrupt_targets(ab, enemies)
                if chan:
                    return ab, max(chan, key=plan.stun_priority)
        except Exception:
            continue
    for ab in abilities:
        try:
            if ab.is_cc() and _ability_damage(ab) > 0 and ab.can_target_enemies():
                targets = _nuke_targets(ab, enemies)      # Marcella only when nobody else is in range
                if targets:
                    return ab, max(targets, key=plan.stun_priority)
        except Exception:
            continue

    best_ab, best_target, best_score = None, None, 0.0
    for ab in abilities:
        try:
            if ab.is_cc() and _ability_damage(ab) <= 0:
                continue
            # Ground spells (Ryth's area stun, Stellar's area) are not is_damage().
            ground = ab.can_target_ground() and not ab.can_target_enemies()
            if ab.is_aoe_damage() or ground:
                target, hits = _best_aoe_center(ab, enemies, focus)
                if target is None or hits <= 0:
                    continue
                score = _ability_damage(ab) * hits
            elif ab.is_damage() and _in_range(ab, focus):
                target = focus
                score = _ability_damage(ab)
            else:
                continue
        except Exception:
            continue
        if score > best_score:
            best_ab, best_target, best_score = ab, target, score

    for ab in abilities:
        try:
            if not (ab.is_cc() and _ability_damage(ab) <= 0 and ab.can_target_enemies()):
                continue
        except Exception:
            continue
        targets = _stun_targets(ab, enemies)
        if not targets:
            continue
        threat = max(targets, key=plan.stun_priority)
        if threat.dps > best_score:
            return ab, threat
    if best_ab is not None and best_score > 0:
        return best_ab, best_target

    for ab in abilities:
        try:
            if not (ab.is_cc() and _ability_damage(ab) <= 0 and ab.can_target_enemies()):
                continue
        except Exception:
            continue
        targets = _stun_targets(ab, enemies)
        if targets:
            return ab, max(targets, key=plan.stun_priority)
    return None


def _cast_spells(me, enemies, focus):
    """One successful cast: the choice from _spell_choice, else a shield."""
    if not me.can_cast():
        return False
    choice = _spell_choice(me, enemies, focus, moved=not me.can_move())
    if choice is not None and _use(choice[0], choice[1]):
        return True
    if not me.can_cast():
        return False
    for ab in me.abilities():
        try:
            if not ab.is_ready() or not ab.is_shield():
                continue
            if not me.can_move() and _excludes_walking(ab):
                continue
            if any(u.pos.chebyshev_distance(me.position()) <= 4 for u in enemies) and ab.use():
                touch()
                return True
        except Exception:
            continue
    return False


def _cast_holding(me, enemies, focus):
    """Cast when the best spell already reaches and forbids walking. True = do not step."""
    if not me.can_cast() or not me.can_move():
        return False
    choice = _spell_choice(me, enemies, focus, moved=False)
    if choice is None or not _excludes_walking(choice[0]):
        return False
    return _use(choice[0], choice[1])


def _basic_attack(me, target, enemies=None):
    if not me.can_attack():
        return False
    if enemies and roster.spec(me.champion_name()).splash:
        splash = plan.best_splash_target(me, enemies)
        if splash is not None:
            target = splash
    if not me.attack_tiles().is_set(target.pos):
        return False
    try:
        me.attack(target.ch)
        touch()
        return True
    except Exception as error:
        log("attack failed", error)
        return False


def fight_turn(me, enemies, hold=False):
    prof.mark("ft.pre")
    focus = pick_focus(me, enemies)
    melee = me.attack_range() <= 1
    plan.try_heal(me)                                        # Willow
    try:
        plan.try_support(me, [(u.pos, 1 if u.melee else 3, u.dps) for u in enemies],
                         [u.pos for u in enemies])           # shield, then Heart of Ruin dash
    except Exception as error:
        log("support failed", error)
    in_reach = any(me.attack_tiles().is_set(u.pos) for u in enemies)
    prof.mark("ft.focus+heal+dash")
    held = False
    if not hold:
        # Range-4 spells forbid walking. Cast them before a step that would cancel them.
        held = _cast_holding(me, enemies, focus)
        prof.mark("ft.cast_holding")
        if (not held and me.can_move() and not me.attack_tiles().is_set(focus.pos)
                and (melee or not in_reach)):
            blocked = _blocked()
            goals = tiles_around(focus.pos, me.attack_range()) & ~blocked
            if not goals.is_empty():
                gap = me.position().chebyshev_distance(focus.pos)
                stepped = step_towards(
                    me, blocked, goals, allow_dash=gap > me.attack_range() + 1)
                prof.mark("ft.step")
                if stepped:
                    focus = pick_focus(me, enemies)
    if not held:
        _cast_spells(me, enemies, focus)
        prof.mark("ft.cast_spells")
    attacked = _basic_attack(me, focus, enemies)
    if not attacked and me.can_attack():                       # focus out of range: hit anything in range
        for u in sorted(enemies, key=lambda u: u.hp):
            if _basic_attack(me, u, enemies):
                attacked = True
                break
    # attack reset: only once an attack was spent, and only when a second hit can land
    pos = me.position()
    reach = me.attack_range()
    can_land = any(u.pos.chebyshev_distance(pos) <= reach for u in enemies)
    if me.can_cast() and not me.can_attack() and can_land:
        for ab in me.abilities():
            if ab.is_ready() and ab.is_attack_reset():
                try:
                    if ab.use():
                        touch()
                        _basic_attack(me, focus, enemies)
                        break
                except Exception:
                    continue


# --------------------------------------------------------------------- retreat

def _danger_zone(enemies):
    danger = cambc.Bitboard()
    for u in enemies:
        danger |= tiles_around(u.pos, u.ch.attack_range() + DANGER_PAD)
    return danger


def _dash_landings(me, blocked):
    pos = me.position()
    obstacles = dash_blocked(pos)
    landings = obstacles.reachable_tiles(pos, 2) & ~blocked
    landings.set(pos, False)
    return landings.positions()


_home = None


def _home_field():
    """Distances to the ally spawn around the terrain (static: computed once, ~430k fuel).

    Units are left out on purpose: it is only used to score tiles and to decide whether
    a recall is worth it, and the candidate tiles are filtered against the units anyway.
    """
    global _home
    if _home is None:
        terrain = terrain_blocked()
        _home = cambc.DistanceField()
        _home.compute(terrain, game_map.spawn_region(Team.ALLY) & ~terrain, cambc.Bitboard())
    return _home


def _escape(me, enemies, kite=False):
    """Run from the `enemies` units (see _escape_from)."""
    return _escape_from(me, [u.pos for u in enemies], kite)

def _ally_positions(me):
    pos = me.position()
    out = []
    for ch in ally_champions():
        try:
            p = ch.position()
            if p != pos and ch.is_alive():
                out.append(p)
        except Exception:
            continue
    return out

def _escape_from(me, epos, kite=False):
    """Move to the tile (walk or dash) that is farthest from `epos` and closest to home.

    Returns True when it moved. False means no tile is better than staying (cornered).
    """
    pos = me.position()
    blocked = _blocked()
    field = _home_field()
    rally = _ally_positions(me)
    if kite and not rally:
        rally = _ghost_spots(me)
    home_w = KITE_HOME_WEIGHT if (kite and rally) else 0.7
    rally_w, rally_cap = (RALLY_WEIGHT, 12) if kite else (0.5, 8)
    camp_zone = camp_danger_zone()

    def score(tile):
        d = field.get(tile)
        d = 200 if d >= 65535 else d
        margin = min(p.chebyshev_distance(tile) for p in epos)
        s = 4 * min(margin, 6) - home_w * d
        if camp_zone.is_set(tile):
            s -= 12                         # never flee into an awake camp's reach
        if rally:
            s -= rally_w * min(rally_cap, min(p.chebyshev_distance(tile) for p in rally))
        return s

    best, best_score, best_dash = None, score(pos), None
    if me.can_move():
        for tile in (tiles_around(pos, 1) & ~blocked).positions():
            if tile != pos and score(tile) > best_score:
                best, best_score, best_dash = tile, score(tile), None
    dash = None
    # Heart of Ruin's dash is a combat nuke: never burn it to run away.
    if me.can_cast() and roster.spec(me.champion_name()).travel_dash:
        dash = next((a for a in me.abilities() if a.is_dash() and a.is_ready()), None)
    if dash is not None:
        for tile in _dash_landings(me, blocked):
            if score(tile) > best_score + 1:      # a dash must clearly beat walking
                best, best_score, best_dash = tile, score(tile), dash
    if best is None:
        return False
    if best_dash is not None:
        try:
            dashed = bool(best_dash.use(best))
            touch()
            return dashed
        except Exception as error:
            log("escape dash failed", error)
            return False
    return safe_move(me, best - pos)


def _step_escapes(me, enemies):
    """True when one walk leaves every enemy's attack range."""
    pos = me.position()
    tiles = [t for t in (tiles_around(pos, 1) & ~_blocked()).positions() if t != pos]
    if not tiles:
        return False
    ranges = []
    for u in enemies:
        try:
            ranges.append((u.pos, u.ch.attack_range()))
        except Exception:
            ranges.append((u.pos, 1 if u.melee else 3))
    for tile in tiles:
        if all(tile.chebyshev_distance(p) > reach for p, reach in ranges):
            return True
    return False


def _stun_chaser(me, enemies):
    """Stun the nearest chaser.

    Returns "stay" when the stun forbids walking and a step would not escape,
    "hit" when the champion can still run, None when nothing was cast.
    """
    if not me.can_cast() or not enemies:
        return None
    escapes = _step_escapes(me, enemies)
    pos = me.position()
    chosen = None
    for ab in me.abilities():
        try:
            if not ab.is_ready() or not _is_stun(ab):
                continue
        except Exception:
            continue
        exclusive = _excludes_walking(ab)
        if exclusive and escapes:
            continue
        damage = _ability_damage(ab)
        targets = _ability_targets(ab, enemies, damage=damage)
        if not targets:
            continue
        target = min(targets, key=lambda u: u.pos.chebyshev_distance(pos))
        # A stun that still allows the run beats standing still for one.
        rank = (1 if exclusive else 0, -_ability_damage(ab))
        if chosen is None or rank < chosen[0]:
            chosen = (rank, ab, target, exclusive)
    if chosen is None:
        return None
    _, ab, target, exclusive = chosen
    if not _use(ab, target):
        return None
    return "stay" if exclusive else "hit"


def _at_spawn(me):
    return game_map.spawn_region(Team.ALLY).is_set(me.position())


def retreat_turn(me, enemies, st, threats=None, kite=False):
    if _at_spawn(me):
        return False
    threats = threats or enemies
    prof.mark("rt.pre")
    if _stun_chaser(me, threats) == "stay":
        return True
    prof.mark("rt.stun_chaser")
    if _escape(me, threats, kite):
        prof.mark("rt.escape")
        return True
    prof.mark("rt.escape")
    return False


def retreat_no_enemies(me, st):
    """Retreat mode with nothing in sight: keep running, then tribute / walk home / recall.

    Returns True when it spent the turn.
    """
    if _at_spawn(me):
        return False                                # the rejoin rule decides
    if _last_enemy_pos is not None and cambc.round_number() - _last_enemy_round < RETREAT_QUIET_TURNS:
        if _escape_from(me, [_last_enemy_pos]):
            return True

    if me.gem_count() > 0 and helper.save_gems(st.tribute_node(me), force=True):
        return True

    blocked = _blocked()
    dist = _home_field().get(me.position())
    if dist >= RECALL_MIN_DIST and st.safe_recall(me):
        return True
    home = game_map.spawn_region(Team.ALLY) & ~blocked
    step_towards(me, blocked, home, key=("home",))  # close to home (or the recall failed): walk
    return True


# ----------------------------------------------------------------------- entry

def _centroid(units):
    n = len(units)
    return cambc.Vec2(round(sum(u.pos.x for u in units) / n), round(sum(u.pos.y for u in units) / n))


def _reset_local_state():
    """The AWAY bit was cleared behind our back (death): forget everything."""
    global _mode, _published, _last_enemy_round, _last_enemy_pos, _zone_target, _join_round, _arrive_round, _decision
    global _chased, _kite, _decision_allies
    if _published:
        clear_zone()
    _chased = False
    _kite = False
    _decision_allies = 0
    _mode = None
    _published = False
    _last_enemy_round = -99
    _last_enemy_pos = None
    _zone_target = None
    _join_round = 0
    _arrive_round = None
    _decision = None
    _enemy_mem.clear()
    _ally_mem.clear()


def _partner(me):
    """Cassi and Issac share their fate: the other one of the pair, if it is in the squad."""
    other = {CT.CASSI: CT.ISSAC, CT.ISSAC: CT.CASSI}.get(me.champion_name())
    return other if other in SQUAD else None


# -------------------------------------------------------------- leaving / joining

def leave_team(me, st):
    """Go AWAY from the camp team. False when the champion cannot leave (nobody can take its capture)."""
    global _away_round
    if st.on_capture_duty() and not st.hand_over_capture():
        return False
    set_away(True)
    _set_flag(ARRIVED_BYTE, False)
    st.arrived = False
    helper.cancel_saving()
    _away_round = cambc.round_number()
    log("LEAVE team at", me.position(), "health", me.health())
    return True


def publish_zone(enemies):
    global _published
    set_zone(_centroid(enemies))
    _published = True


def publish_call(me):
    """Help call: the zone is OUR position, so helpers converge on us while we fall back."""
    global _published
    set_zone(me.position())
    _published = True


def on_dead():
    """A dead champion must not leave a stale call / AWAY state behind (it would lure allies)."""
    if _mode is not None or _published or _kite:
        _reset_local_state()


def unpublish_zone():
    global _published
    if _published:
        clear_zone()
        _published = False


def rejoin(me, st):
    """Back to the camp team: "I'm back, wait for me"."""
    global _mode, _zone_target, _arrive_round, _chased, _no_join_until, _kite
    _no_join_until = cambc.round_number() + REJOIN_COOLDOWN
    set_away(False)
    if _chased:
        # We followed the enemy: re-plan the camp from where the chase ended (never near the
        # enemy spawn). Forced when the chase took us far from the current target.
        target = camp_position(MEM[TARGET_ID_BYTE]) if MEM[TARGET_ID_BYTE] != NONE else None
        far = target is not None and target.chebyshev_distance(me.position()) > REPLAN_FAR_DIST
        st.request_replan(me.position(), force=far)
    _chased = False
    _kite = False
    _mode = None
    _zone_target = None
    _arrive_round = None
    unpublish_zone()
    log("REJOIN at", me.position(), "health", me.health())


def visible_away_allies(me):
    """Allies in vision that are AWAY: the ones that "informed" us about the hunt."""
    name = me.champion_name()
    out = []
    for ch in ally_champions():
        try:
            if ch.champion_name() != name and is_away_name(ch.champion_name()):
                out.append(ch)
        except Exception:               # left vision while being read
            continue
    return out


def maybe_join(me, st):
    """No enemy in sight and not away: join an AWAY ally's hunt. True if joined."""
    global _mode, _zone_target, _join_round, _arrive_round, _away_round
    if cambc.round_number() < _no_join_until:
        return False
    zone = get_zone()
    if zone == 0:
        return False
    # A published zone (kept alive only by a living, away champion) is the call: no need to
    # have the caller in vision, otherwise helpers farther than 8 tiles never come.
    if st.on_capture_duty():
        return False
    if me.health() < JOIN_MIN_HEALTH * me.max_health() or me.gem_count() > JOIN_MAX_GEMS:
        return False
    centre = zone_decode(zone)
    if centre.chebyshev_distance(me.position()) > JOIN_MAX_DIST or near_enemy_base(centre):
        return False

    set_away(True)
    _set_flag(ARRIVED_BYTE, False)
    st.arrived = False
    helper.cancel_saving()
    _mode = "join"
    _zone_target = centre
    _join_round = _away_round = cambc.round_number()
    _arrive_round = None
    log("JOIN hunt at zone", centre, "from", me.position())
    return True


def _walk_near(me, centre, radius, fallback_radius):
    """One step towards the tiles around `centre` (which may be a wall)."""
    blocked = _blocked()
    goals = tiles_around(centre, radius) & ~blocked
    if goals.is_empty():
        goals = tiles_around(centre, fallback_radius) & ~blocked
    if not goals.is_empty():
        step_towards(me, blocked, goals, key=("near", centre.x, centre.y, radius))


def away_turn(me, st):
    """No enemy in sight and this champion is away. True = turn spent."""
    global _mode, _zone_target, _arrive_round, _chased, _kite
    rnd = cambc.round_number()

    if _mode in ("fight", "join"):
        partner = _partner(me)
        if (partner is not None and not is_away_name(partner) and not _is_dead(partner)
                and rnd - _away_round >= PARTNER_GRACE
                and me.health() >= REJOIN_HEALTH * me.max_health()):   # a wounded one retreats instead
            rejoin(me, st)                  # Cassi and Issac leave and come back together
            return False

    if _mode == "fight":
        if me.health() < REJOIN_HEALTH * me.max_health():
            unpublish_zone()
            _mode = "retreat"
        elif (_last_enemy_pos is not None
              and rnd - _last_enemy_round <= (FIGHT_CHASE_TURNS if me.attack_range() <= 1
                                              else RANGED_CHASE_TURNS)
              and not near_enemy_base(_last_enemy_pos)
              and not (_last_enemy_pos.chebyshev_distance(me.position()) <= 2
                       and visible_tiles().is_set(_last_enemy_pos))):   # arrived, nobody there
            _chased = True
            _walk_near(me, _last_enemy_pos, me.attack_range(), 1)
            return True
        else:
            rejoin(me, st)
            return False

    if _mode == "join":
        zone = get_zone()
        if zone != 0:
            _zone_target = zone_decode(zone)        # the fight moved
        if _zone_target is None or rnd - _join_round > JOIN_TIMEOUT:
            rejoin(me, st)
            return False
        if _zone_target.chebyshev_distance(me.position()) <= 3:
            if _arrive_round is None:
                _arrive_round = rnd
            if rnd - max(_arrive_round, _last_enemy_round) >= JOIN_QUIET_TURNS:
                rejoin(me, st)
                return False
            return True
        _walk_near(me, _zone_target, 3, 6)
        return True

    if _mode == "retreat":
        if _at_spawn(me):
            if me.health() >= me.max_health():
                rejoin(me, st)
            return False
        if _kite:
            healthy = me.health() >= REJOIN_HEALTH * me.max_health()
            if healthy and rnd - _last_enemy_round <= CALL_PATIENCE:
                return True                 # hold the call: helpers are on their way
            if healthy:
                rejoin(me, st)              # nobody came back to fight: carry on with the camps
                return False
            _kite = False
            unpublish_zone()
        if (me.health() >= RETREAT_REJOIN_HEALTH * me.max_health()
                and rnd - _last_enemy_round >= RETREAT_QUIET_TURNS):
            rejoin(me, st)                  # stepped back from a fight we did not take: no reason to walk home
            return False
        return retreat_no_enemies(me, st)

    # _mode is None: camp_fight set AWAY (recall / camp retreat). Its own logic keeps running.
    if _at_spawn(me) and me.health() >= me.max_health():
        rejoin(me, st)
    return False


# ----------------------------------------------------------------------- entry

def hunt_turn(me, st):
    """Fight, flee, join a hunt or come back. True = turn spent (skip the rest of the turn)."""
    global _mode, _last_fight_round, _last_enemy_round, _last_enemy_pos, _arrive_round, _away_round
    global _decision, _kite, _chased
    rnd = cambc.round_number()

    # A. housekeeping
    if _mode is not None and not is_away():          # bit cleared by report_dead: forget everything
        _reset_local_state()
    if away_mask() == 0 and get_zone() != 0:
        clear_zone()
    if me.is_submitting_gems():                      # never interrupt a tribute
        return False
    try:
        if me.buffs().has_stun():                    # stunned: every action would raise
            return True
    except Exception:
        pass

    prof.mark("ht.pre")
    _note_allies()
    plan.try_altar_lock(me)                          # lock an altar an enemy is tributing at
    prof.mark("ht.note+lock")
    seen = all_visible_enemies()                     # one snapshot pass per turn
    prof.mark("ht.snap")
    pos = me.position()
    enemies = [u for u in seen if u.pos.chebyshev_distance(pos) <= ENGAGE_RADIUS]
    if in_strike():
        # A hole is not cover for vision. Chasing a champion seen on the next island
        # pulls one dasher out of the camp and the others die finishing it alone.
        enemies = [u for u in enemies if u.pos.chebyshev_distance(pos) <= 3]
        if not enemies:
            if is_away():
                _chased = False                 # vision across a hole is not a reason to drop the island
                rejoin(me, st)
            return False
    assessed = assessed_enemies(me, seen)            # also refreshes the memory every turn
    prof.mark("ht.assessed")
    if enemies:
        _last_enemy_round = rnd
        _last_enemy_pos = _centroid(enemies)
        _arrive_round = None
    elif _decision is not None and rnd - _last_enemy_round > DECISION_RESET:
        _decision = None

    # B. enemies in sight
    if enemies:
        # The capturer only reacts to enemies that are really on top of it.
        if st.on_capture_duty() and min(u.pos.chebyshev_distance(pos) for u in enemies) > 3:
            return False

        st.request_replan(_last_enemy_pos)

        allies = nearby_allies(me)
        prof.mark("ht.allies")
        fight, ratio, required = decide(me, assessed, allies)
        prof.mark("ht.decide")
        if not is_away() and not leave_team(me, st):
            _set_flag(ARRIVED_BYTE, False)
            helper.cancel_saving()
            fight_turn(me, enemies, hold=_at_spawn(me))
            return True

        if _mode is None:                            # AWAY was set by camp_fight: hunt takes over
            _away_round = rnd
        if fight:
            _mode = "fight"
            _kite = False
            _last_fight_round = rnd
            helper.cancel_saving()
            publish_zone(enemies)
            fight_turn(me, enemies)
            return True

        # Not strong enough with what we SEE. If unseen squad mates could still reach us and
        # would tip the fight, fall back TOWARDS them and call them, instead of running home.
        kite, ratio2 = False, ratio
        ghosts = reinforcements(me, allies)
        if ghosts:
            ratio2, _req, panic2 = assess(me, assessed, allies + ghosts)
            kite = ratio2 >= required and not panic2
        _mode = "retreat"
        if kite:
            if not _kite:
                log("KITE towards allies: ratio %.2f -> %.2f with %d unseen" % (ratio, ratio2, len(ghosts)))
            _kite = True
            publish_call(me)
        else:
            _kite = False
            unpublish_zone()
        if retreat_turn(me, enemies, st, seen, kite=kite):
            return True
        # At spawn: heal, shop and shoot from here. Cornered elsewhere: sell our life dearly.
        fight_turn(me, enemies, hold=_at_spawn(me))
        return True

    # C. no enemy in sight
    if is_away():
        return away_turn(me, st)
    return maybe_join(me, st) and away_turn(me, st)