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
carriers preferred), stun the most dangerous enemy, cast damage, attack, reset.
Retreat (retreat_turn): stun chasers, run (walk or dash) to maximise distance
from enemies while heading home, tribute if an altar is close, recall only when
out of reach (damage cancels a recall).
"""
import cambc
from cambc import game_map

import bots.helper as helper
from bots.common import ARRIVED_BYTE, log, safe_move, _set_flag
from bots.camp_fight import step_towards, tiles_around, _excludes_walking

Team = cambc.Team

ENGAGE_RADIUS = 7        # enemies farther than this are ignored
ALLY_RADIUS = 8          # allies farther than this from us are not counted as helping
BASE_RATIO = 1.25        # power ratio needed to START a fight
CONTINUE_RATIO = 0.9     # power ratio needed to KEEP fighting
PANIC_HEALTH = 0.25      # own health fraction that forces a retreat
DANGER_PAD = 2           # tiles added to an enemy's attack range when building its danger zone
SAFE_RECALL_DIST = 9     # start a recall only when every enemy is at least this far

_last_fight_round = -10  # last round we decided to fight (for hysteresis)


# ------------------------------------------------------------------ unit stats

class _U:
    """Snapshot of one champion: damage per turn, health, position, gems."""
    __slots__ = ("ch", "name", "dps", "hp", "pos", "melee", "gems", "stunned")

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


def _snap(chs):
    out = []
    for ch in chs:
        try:
            if ch.is_alive():
                out.append(_U(ch))
        except Exception:        # left vision while being read
            continue
    return out


def visible_enemies(me):
    pos = me.position()
    return [u for u in _snap(cambc.champions(Team.ENEMY))
            if u.pos.chebyshev_distance(pos) <= ENGAGE_RADIUS]


def nearby_allies(me):
    """Allies in vision close enough to join, plus ourselves (deduplicated)."""
    pos = me.position()
    mine = _U(me)
    units = {mine.name: mine}
    for u in _snap(cambc.champions(Team.ALLY)):
        if u.name not in units and u.pos.chebyshev_distance(pos) <= ALLY_RADIUS:
            units[u.name] = u
    return list(units.values())


# -------------------------------------------------------------------- decision

def assess(me, enemies, allies):
    """(fight?, ratio, required) for our nearby squad against `enemies`."""
    a_dps = sum(u.dps for u in allies)
    a_hp = sum(u.hp for u in allies)
    e_dps = sum(u.dps for u in enemies)
    e_hp = sum(u.hp for u in enemies)
    ratio = (a_dps * a_hp) / max(e_dps * e_hp, 1e-6)

    engaged = cambc.round_number() - _last_fight_round <= 1
    required = CONTINUE_RATIO if engaged else BASE_RATIO
    required -= min(0.30, sum(u.gems for u in enemies) / 150.0)   # prize
    required += min(0.40, sum(u.gems for u in allies) / 100.0)    # what we could lose

    panic = me.health() < PANIC_HEALTH * me.max_health()
    return (ratio >= required and not panic), ratio, required


def should_fight(me=None):
    """Public yes/no helper: True = fight, False = retreat, None = no enemy around."""
    me = me or cambc.me()
    enemies = visible_enemies(me)
    if not enemies:
        return None
    return assess(me, enemies, nearby_allies(me))[0]


# ----------------------------------------------------------------------- fight

def _blocked():
    blocked = (game_map.walls() | game_map.holes() | game_map.altars()
               | game_map.spawn_region(Team.ENEMY) | cambc.vision.champion_tiles()
               | cambc.vision.camp_tiles() | cambc.vision.teleport_tiles())
    blocked.set(cambc.me().position(), False)
    return blocked


def _burst(me):
    """Damage we can put out this turn: basic attack + ready damage spells."""
    total = me.strength()
    for ab in me.abilities():
        try:
            if ab.is_ready() and ab.is_damage():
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
        return bool(ab.use(target.pos if ab.can_target_ground() else target.ch))
    except Exception as error:
        log("ability failed", error)
        return False


def _in_range(ab, u):
    try:
        return ab.valid_tiles().is_set(u.pos)
    except Exception:
        return False


def _best_aoe_center(ab, enemies):
    best, best_n = None, 0
    for u in enemies:
        if not _in_range(ab, u):
            continue
        n = sum(1 for v in enemies if v.pos.chebyshev_distance(u.pos) <= 1)
        if n > best_n:
            best, best_n = u, n
    return best


def _cast_spells(me, enemies, focus):
    """One successful cast per turn: stun > damage > shield."""
    if not me.can_cast():
        return False
    moved = not me.can_move()
    abilities = [a for a in me.abilities() if a.is_ready()]
    if moved:
        abilities = [a for a in abilities if not _excludes_walking(a)]

    # 1. crowd control on the most dangerous enemy that is not stunned yet
    for ab in abilities:
        if ab.is_cc() and ab.can_target_enemies():
            targets = [u for u in enemies if not u.stunned and _in_range(ab, u)]
            if targets and _use(ab, max(targets, key=lambda u: u.dps)):
                return True
    # 2. damage: area where it hits 2+, otherwise single target on the focus
    for ab in abilities:
        if not ab.is_damage() or ab.is_cc():
            continue
        if ab.is_aoe_damage():
            centre = _best_aoe_center(ab, enemies)
            if centre is not None and _use(ab, centre):
                return True
        elif _in_range(ab, focus) and _use(ab, focus):
            return True
    # 3. self shield when enemies are close
    for ab in abilities:
        if ab.is_shield() and any(u.pos.chebyshev_distance(me.position()) <= 4 for u in enemies):
            try:
                if ab.use():
                    return True
            except Exception:
                pass
    return False


def _basic_attack(me, target):
    if not me.can_attack() or not me.attack_tiles().is_set(target.pos):
        return False
    try:
        me.attack(target.ch)
        return True
    except Exception as error:
        log("attack failed", error)
        return False


def fight_turn(me, enemies):
    focus = pick_focus(me, enemies)
    melee = me.attack_range() <= 1

    # Close the gap. Ranged champions that move cannot attack this turn, so they only
    # walk when no enemy is already in attack range.
    in_reach = any(me.attack_tiles().is_set(u.pos) for u in enemies)
    if me.can_move() and not me.attack_tiles().is_set(focus.pos) and (melee or not in_reach):
        blocked = _blocked()
        goals = tiles_around(focus.pos, me.attack_range()) & ~blocked
        if not goals.is_empty():
            step_towards(me, blocked, goals)
        if not melee:
            return
        focus = pick_focus(me, enemies)

    _cast_spells(me, enemies, focus)
    attacked = _basic_attack(me, focus)
    if not attacked and me.can_attack():                       # focus out of range: hit anything in range
        for u in sorted(enemies, key=lambda u: u.hp):
            if _basic_attack(me, u):
                attacked = True
                break
    # attack reset: only worth it once the basic attack was already spent
    if me.can_cast() and not me.can_attack():
        for ab in me.abilities():
            if ab.is_ready() and ab.is_attack_reset():
                try:
                    if ab.use():
                        _basic_attack(me, focus)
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
    obstacles = (game_map.walls() | game_map.altars() | game_map.spawn_region(Team.ENEMY)
                 | cambc.vision.champion_tiles() | cambc.vision.camp_tiles())
    obstacles.set(pos, False)
    landings = obstacles.reachable_tiles(pos, 2) & ~blocked
    landings.set(pos, False)
    return landings.positions()


def _escape(me, enemies):
    """Move to the tile (walk or dash) that is farthest from enemies and closest to home.

    Returns True when it moved. False means no tile is better than staying (cornered).
    """
    pos = me.position()
    blocked = _blocked()
    home = game_map.spawn_region(Team.ALLY) & ~blocked
    field = cambc.DistanceField()
    field.compute(blocked, home, cambc.Bitboard())
    epos = [u.pos for u in enemies]

    def score(tile):
        d = field.get(tile)
        d = 200 if d >= 65535 else d
        margin = min(p.chebyshev_distance(tile) for p in epos)
        return 4 * min(margin, 6) - 0.7 * d

    best, best_score, best_dash = None, score(pos), None
    if me.can_move():
        for tile in (tiles_around(pos, 1) & ~blocked).positions():
            if tile != pos and score(tile) > best_score:
                best, best_score, best_dash = tile, score(tile), None
    dash = None
    if me.can_cast():
        dash = next((a for a in me.abilities() if a.is_dash() and a.is_ready()), None)
    if dash is not None:
        for tile in _dash_landings(me, blocked):
            if score(tile) > best_score + 1:      # a dash must clearly beat walking
                best, best_score, best_dash = tile, score(tile), dash
    if best is None:
        return False
    if best_dash is not None:
        try:
            return bool(best_dash.use(best))
        except Exception as error:
            log("escape dash failed", error)
            return False
    return safe_move(me, best - pos)


def _stun_chaser(me, enemies):
    """Stun the nearest enemy before running, if the stun does not forbid walking."""
    if not me.can_cast():
        return False
    pos = me.position()
    for ab in me.abilities():
        if not (ab.is_ready() and ab.is_cc() and ab.can_target_enemies()) or _excludes_walking(ab):
            continue
        targets = [u for u in enemies if not u.stunned and _in_range(ab, u)]
        if targets and _use(ab, min(targets, key=lambda u: u.pos.chebyshev_distance(pos))):
            return True
    return False


def retreat_turn(me, enemies, st):
    pos = me.position()
    if game_map.spawn_region(Team.ALLY).is_set(pos):
        return False                                # home: let the normal turn shop / heal

    danger = _danger_zone(enemies)
    nearest = min(u.pos.chebyshev_distance(pos) for u in enemies)

    if not danger.is_set(pos) and nearest >= SAFE_RECALL_DIST:
        # Out of reach: bank the gems if an altar is very close, else recall.
        if me.gem_count() > 0 and helper.save_gems(st.tribute_node(me), force=True):
            return True
        if not me.is_recalling():
            return st.start_recall(me)
        return True

    _stun_chaser(me, enemies)
    if _escape(me, enemies):
        return True
    return False                                    # cornered: caller fights


# ----------------------------------------------------------------------- entry

def hunt_turn(me, st):
    """Fight or flee when enemy champions are around. True = turn spent."""
    global _last_fight_round
    enemies = visible_enemies(me)
    if not enemies:
        return False

    # The capturer only reacts to enemies that are really on top of it.
    if st.on_capture_duty() and min(u.pos.chebyshev_distance(me.position()) for u in enemies) > 3:
        return False

    allies = nearby_allies(me)
    fight, ratio, required = assess(me, enemies, allies)
    _set_flag(ARRIVED_BYTE, False)                  # squad plan is paused while we deal with enemies

    if fight:
        _last_fight_round = cambc.round_number()
        helper.cancel_saving()
        log("FIGHT ratio %.2f >= %.2f vs %d enemies" % (ratio, required, len(enemies)))
        fight_turn(me, enemies)
        return True

    log("RETREAT ratio %.2f < %.2f" % (ratio, required))
    if retreat_turn(me, enemies, st):
        return True
    fight_turn(me, enemies)                         # cornered: sell our life dearly
    return True
