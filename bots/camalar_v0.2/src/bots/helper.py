from cambc import game_map
import math
import sys
import cambc

from bots.camp_fight import SQUAD, DEAD_BYTE

Team = cambc.Team
CT = cambc.ChampionType

# Set to True to also echo logs to stderr, which `cambc run` shows live in the
# terminal as "team X: ...". With False they only go to team-X.stdout in the replay bundle.
ECHO_STDERR = False


def log(*args):
    """Shared logger. Tags each line with the champion (or DRAFT before it exists)."""
    try:
        tag = CT.to_string(cambc.me().champion_name()).split(".")[-1]
    except Exception:
        tag = "DRAFT"
    print(f"[{tag}]", *args, flush=True)
    if ECHO_STDERR:
        print(f"[{tag}]", *args, file=sys.stderr, flush=True)

FOCUS_MULTIPLIERS = {
    CT.CASSI: 2.0,
    CT.ISSAC: 0.0,
    CT.RYTH: 1.0,
    CT.VESPER_VALE: 0.0,
    CT.PRISM: 2.5,       # 1.5 + 1.0
    CT.STELLAR: 3.4,     # 2.0 + 1.4
    CT.VENDETTA: 0.0,
    CT.MARCELLA: 2.0,
    CT.TAVI: 2.2,
}

HEALTH_MULTIPLIERS = {
    CT.CASSI: 0.4,
    CT.ISSAC: 0.7,
    CT.RYTH: 1.0,
    CT.VESPER_VALE: 0.0,
    CT.PRISM: 0.4,       
    CT.STELLAR: 0.4,     
    CT.VENDETTA: 0.7,
    CT.MARCELLA: 0.4,
    CT.TAVI: 0.3,
}

# Last stats seen for each allied champion type: (strength, focus, health).
# A champion that walks out of vision (e.g. to collect loot) cannot be read any
# more, so we remember what we saw while it was still next to us.
_last_seen = {}


def _is_dead(name) -> bool:
    if name not in SQUAD:
        return False
    return bool(cambc.shared_memory[DEAD_BYTE] & (1 << SQUAD.index(name)))


def observe_allies():
    """Save the details of every ally currently in vision. Call once per turn."""
    for ch in cambc.champions(Team.ALLY):
        try:
            _last_seen[ch.champion_name()] = (ch.strength(), ch.focus(), ch.health())
        except Exception:  # not in vision: keep the previous snapshot
            pass


def _strength_of(name, strength, focus) -> float:
    return strength + FOCUS_MULTIPLIERS.get(name, 0.0) * focus / 8


def _health_of(name, health, focus) -> float:
    return health + HEALTH_MULTIPLIERS.get(name, 0.0) * focus / 8


def damage_and_health(only=None):
    """Total (damage, health) of the allied squad, including this champion.

    Uses live stats for allies in vision (and refreshes their snapshot), and
    the last saved snapshot for allies we can no longer see. Allies we have
    never seen count as zero. Dead squad members are ignored.

    only: optional iterable of ChampionType; when given, only those champions
    are counted (e.g. the ones ready to fight).
    """
    observe_allies()

    if only is not None:
        names = set(only)
    else:
        names = {cambc.me().champion_name()}
        for ch in cambc.champions(Team.ALLY):
            names.add(ch.champion_name())

    t_dmg = 0.0
    t_hth = 0.0
    for name in names:
        if _is_dead(name):
            continue
        seen = _last_seen.get(name)
        if seen is None:
            continue
        strength, focus, health = seen
        t_dmg += _strength_of(name, strength, focus)
        t_hth += _health_of(name, health, focus)

    return t_dmg, t_hth


def respawn_round(target):
    """Round at which the camp group at `target` is alive again if cleared now."""
    try:
        timer = game_map.camp(target).camp_group().max_respawn_timer()
    except Exception:
        timer = cambc.constants.RESPAWN_TIME
    return cambc.round_number() + timer + 6 # 6 rounds to loot the camp


def unavailable(cleared):
    """Labels in `cleared` ({label: round alive again}) that have not respawned yet."""
    now = cambc.round_number()
    return {label for label, ready in cleared.items() if ready > now}


def pick_next_target(tables, node, excluded):
    """Best reachable camp from `node` that is not in `excluded`.

    Returns (label, (x, y)) or None. Used both live and to precompute ahead.
    """
    dmg, hth = damage_and_health()
    for label in tables.best_camps_from(node, dmg, hth):
        if label in excluded:
            continue
        if tables.distance(node, label) == math.inf:
            continue
        return label, tuple(tables.camp(label)["coords"])
    return None