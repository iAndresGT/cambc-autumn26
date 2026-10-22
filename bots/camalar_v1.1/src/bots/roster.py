"""THE one file to edit when changing the team.

Everything champion-specific (builds, stat weights, retreat thresholds, capture
order, dash behaviour, draft preference) lives in SPECS / DRAFT_PLAN below.
common.py, helper.py, builds.py, camp_fight.py, hunt.py, main.py and draft.py
all derive their tables from here.

  * swap a champion in/out of the team  -> edit DRAFT_PLAN
  * add / retune a champion             -> edit its Spec
Imports only cambc + bots.shards (no cycles).
"""
import cambc
from bots import shards as S

CT = cambc.ChampionType
CD = cambc.ChampionDraft

MAX_BODIES = 6          # one bit per squad member in shared memory
DEFAULT_RESPAWN = 80    # fallback camp respawn (rounds) if the API cannot tell

_DEFAULTS = dict(
    field_shop=False,    # can buy shards anywhere (Tavi)
    dmg_mult=0.0,        # sum of Focus multipliers of the damaging slots (helper power estimate)
    hp_mult=0.0,         # effective-HP weight; helper uses health + hp_mult * focus / 8.
                         # Shields/heals: 4 x the Focus multiplier (= half their value per fight).
    retreat_frac=0.3,    # camp retreat below this health fraction
    panic_frac=None,     # hunt panic threshold (None = hunt default)
    capture_rank=50,     # lower captures first
    gem_capture=False,   # preferred capturer of pure-gem camps (Marcella: 2 gold per gem tributed)
    gold_capture=0.0,    # extra gold share (Vesper 0.33): double weight in the gold-camp round robin
    travel_dash=False,   # uses its dash to walk faster
    combat_dash=False,   # dash is an attack (Heart of Ruin): never used for travel
    kill_first=False,    # finish any monster killable this turn first (Vendetta passive)
    splash=False,        # basic attacks splash radius 1 (Varg): pick the target with most neighbours
    aggro_bias=None,     # camp-fight turn priority bias
    role="melee",        # draft composition: tank | melee | ranged | support
    tags=(),             # draft scoring: aoe stun shield heal gold gem tank burst melee
)


class Spec:
    def __init__(self, build, repeat, **kw):
        bad = set(kw) - set(_DEFAULTS)
        assert not bad, "unknown Spec fields: %s" % sorted(bad)
        self.build = tuple(build)
        self.repeat = repeat
        self.__dict__.update(_DEFAULTS)
        self.__dict__.update(kw)


SPECS = {
    CT.CASSI: Spec(
        (S.POWER_FOCUS, S.TREASURE_FOCUS, S.MONSTER_HP, S.DURABILITY_FOCUS,
         S.JUNGLE_FOCUS, S.HOME_HP, S.BRUISER_FOCUS), S.POWER_FOCUS,
        dmg_mult=2.0, hp_mult=0.4, retreat_frac=0.5, panic_frac=0.5, capture_rank=90,
        role="ranged", tags=("burst", "stun")),
    CT.ISSAC: Spec(
        (S.DURABILITY_HP, S.POWER_STR, S.MONSTER_STR, S.JUNGLE_HP,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        hp_mult=0.7, retreat_frac=0.5, panic_frac=0.5, capture_rank=30,
        travel_dash=True, role="tank", tags=("tank",)),
    CT.RYTH: Spec(
        (S.DURABILITY_HP, S.TREASURE_HP, S.POWER_HP, S.JUNGLE_HP,
         S.MONSTER_HP, S.HOME_HP, S.BRUISER_HP), S.POWER_HP,
        dmg_mult=1.0, hp_mult=1.0, capture_rank=50, aggro_bias=0.25,
        role="tank", tags=("aoe", "stun", "tank")),
    CT.VESPER_VALE: Spec(
        (S.TREASURE_STR, S.POWER_STR, S.MONSTER_STR, S.JUNGLE_HP,
         S.DURABILITY_HP, S.HOME_HP), S.POWER_STR,
        capture_rank=60, gold_capture=0.33, travel_dash=True,
        role="ranged", tags=("gold",)),
    CT.VENDETTA: Spec(
        (S.POWER_STR, S.TREASURE_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.JUNGLE_HP, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        hp_mult=0.8, capture_rank=20, travel_dash=True, kill_first=True, aggro_bias=0.0,
        role="melee", tags=("melee", "burst")),
    CT.STELLAR: Spec(
        (S.POWER_FOCUS, S.DURABILITY_HP, S.MONSTER_FOCUS, S.TREASURE_FOCUS,
         S.JUNGLE_FOCUS, S.HOME_HP, S.BRUISER_FOCUS), S.POWER_FOCUS,
        dmg_mult=3.4, hp_mult=0.4, capture_rank=80,
        role="ranged", tags=("burst", "aoe")),
    CT.PRISM: Spec(
        (S.POWER_FOCUS, S.JUNGLE_HP, S.MONSTER_FOCUS, S.TREASURE_FOCUS,
         S.DURABILITY_HP, S.HOME_HP, S.BRUISER_FOCUS), S.POWER_FOCUS,
        dmg_mult=2.5, capture_rank=70,
        role="ranged", tags=("stun", "aoe", "burst")),
    CT.MARCELLA: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=2.0, capture_rank=35, gem_capture=True,
        role="tank", tags=("tank", "gem")),
    CT.WILLOW: Spec(
        (S.DURABILITY_HP, S.POWER_HP, S.JUNGLE_HP, S.TREASURE_HP,
         S.MONSTER_STR, S.HOME_HP), S.POWER_HP,
        hp_mult=12.0, capture_rank=85, role="support", tags=("heal",)),  # heal 3xF
    CT.REN: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_HP, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=1.25, hp_mult=0.2, capture_rank=10, travel_dash=True, aggro_bias=0.0,
        role="tank", tags=("stun", "tank")),
    CT.VARG: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        hp_mult=10.0, capture_rank=56, splash=True,               # shield 2.5xF
        role="tank", tags=("aoe", "shield", "tank")),
    CT.TAVI: Spec(
        (S.POWER_STR, S.TREASURE_STR, S.MONSTER_STR, S.DURABILITY_HP,
         S.JUNGLE_HP, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        field_shop=True, dmg_mult=1.4, hp_mult=0.3, capture_rank=40,   # slot 1 is 1.4xF (rules)
        role="ranged", tags=("stun", "burst")),
    CT.HEART_OF_RUIN: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=1.75, hp_mult=6.0, retreat_frac=0.2, panic_frac=0.15,   # shield 1.5xF
        capture_rank=55, combat_dash=True, role="tank",
        tags=("aoe", "stun", "shield", "tank")),
}

# Draft id -> bodies it creates.
PICKS = {
    CD.CASSI_AND_ISSAC: (CT.CASSI, CT.ISSAC),
    CD.STELLAR: (CT.STELLAR,),
    CD.REN: (CT.REN,),
    CD.RYTH: (CT.RYTH,),
    CD.TAVI: (CT.TAVI,),
    CD.VENDETTA: (CT.VENDETTA,),
    CD.VARG: (CT.VARG,),
    CD.MARCELLA: (CT.MARCELLA,),
    CD.HEART_OF_RUIN: (CT.HEART_OF_RUIN,),
    CD.PRISM: (CT.PRISM,),
    CD.WILLOW: (CT.WILLOW,),
    CD.VESPER_VALE: (CT.VESPER_VALE,),
}

# Draft preference, best first (map features and enemy picks adjust it, see choose_pick).
DRAFT_PLAN = [CD.CASSI_AND_ISSAC, CD.STELLAR, CD.REN, CD.RYTH, CD.TAVI,
              CD.VENDETTA, CD.VARG, CD.MARCELLA, CD.HEART_OF_RUIN,
              CD.PRISM, CD.WILLOW, CD.VESPER_VALE]

# Squad index order: plan order first, then anything else. Every bot instance must agree on it.
PICK_ORDER = DRAFT_PLAN + [d for d in PICKS if d not in DRAFT_PLAN]


def validate():
    """Fail loudly at import instead of a champion silently idling."""
    for d, bodies in PICKS.items():
        assert 1 <= len(bodies) <= 2, d
        for b in bodies:
            assert b in SPECS, "missing Spec for %s" % cambc.ChampionType.to_string(b)
    for ct, s in SPECS.items():
        assert s.build and s.repeat is not None, "empty build %s" % ct
        assert not (s.combat_dash and s.travel_dash), "dash role clash %s" % ct
        assert s.role in ("tank", "melee", "ranged", "support"), "bad role %s" % ct
    assert set(DRAFT_PLAN) <= set(PICKS), "DRAFT_PLAN has unknown picks"
    assert set(BASE_SCORE) == set(PICKS), "BASE_SCORE / PICKS mismatch"


def spec(name):
    """Spec of a champion type (a neutral one for unknown types)."""
    return SPECS.get(name) or _NEUTRAL


_NEUTRAL = Spec((S.POWER_STR,), S.POWER_STR)


# ----------------------------------------------------------- derived tables

def draft_roster():
    return [(d, PICKS[d]) for d in DRAFT_PLAN]


def capture_priority():
    return sorted(SPECS, key=lambda ct: SPECS[ct].capture_rank)


def retreat_fractions():
    return {ct: s.retreat_frac for ct, s in SPECS.items()}


def panic_fractions():
    return {ct: s.panic_frac for ct, s in SPECS.items() if s.panic_frac is not None}


def dashers():
    return tuple(ct for ct, s in SPECS.items() if s.travel_dash)


def aggro_biases():
    return {ct: s.aggro_bias for ct, s in SPECS.items() if s.aggro_bias is not None}


# --------------------------------------------------------------------- draft

FORCED = ("HEART_OF_RUIN", "VESPER_VALE", "RYTH", "MARCELLA", "VENDETTA")      # experiments only: ChampionDraft names (strings) drafted in this order, e.g. ("TAVI",)

# Intrinsic pick value. Cassi & Issac is priced as two bodies. Map tags and
# composition bonuses (below) are large enough to swap the 3rd–5th pick, not
# to drop the duo on a normal map.
BASE_SCORE = {
    CD.CASSI_AND_ISSAC: 6,
    CD.STELLAR: 6.6,
    CD.REN: 6.1,
    CD.RYTH: 5.7,
    CD.TAVI: 5.5,
    CD.VENDETTA: 5.1,
    CD.VARG: 4.9,
    CD.MARCELLA: 4.7,
    CD.HEART_OF_RUIN: 10,
    CD.PRISM: 4.1,
    CD.VESPER_VALE: 3.7,
    CD.WILLOW: 3.1,
}

# Tags that a map can ask for. Extra keys in `features` (n, altars, ...) are ignored.
MAP_TAGS = ("aoe", "stun", "shield", "heal", "gold", "gem", "tank", "burst", "melee")

# Pairs that cover the same job: taking the second copy is usually a waste.
OVERLAP = (
    (CD.STELLAR, CD.PRISM),           # ranged AoE mages
    (CD.VARG, CD.HEART_OF_RUIN),      # splash tank + shield
    (CD.RYTH, CD.HEART_OF_RUIN),      # aoe-stun frontliners
    (CD.WILLOW, CD.HEART_OF_RUIN),    # sustain without a carry
)


def _pick_tags(d):
    tags = set()
    for b in PICKS[d]:
        tags.update(SPECS[b].tags)
    return tags


def _pick_roles(d):
    return [SPECS[b].role for b in PICKS[d]]


def _team_roles(picks):
    roles = []
    tags = []
    for d in picks:
        roles.extend(_pick_roles(d))
        tags.extend(_pick_tags(d))
    return roles, tags


def _count(seq, value):
    n = 0
    for x in seq:
        if x == value:
            n += 1
    return n


def _score_pick(d, mine, enemy_bodies, n, features):
    """How well `d` fits this map and the champions already picked."""
    tags = _pick_tags(d)
    roles = _pick_roles(d)
    have_roles, have_tags = _team_roles(mine)
    slots_left = n - len(mine)          # including this pick
    features = features or {}

    score = BASE_SCORE.get(d, 4.0)
    # Tiny DRAFT_PLAN bias only breaks ties (map + composition decide the rest).
    try:
        score -= 0.05 * DRAFT_PLAN.index(d)
    except ValueError:
        score -= 0.6

    for tag in MAP_TAGS:
        w = features.get(tag, 0.0)
        if w and tag in tags:
            score += w

    tanks = _count(have_roles, "tank")
    ranged = _count(have_roles, "ranged")
    support = _count(have_roles, "support")
    want_tank = "tank" in roles
    want_ranged = "ranged" in roles
    want_support = "support" in roles

    if tanks == 0 and want_tank:
        score += 2.2 if slots_left <= 2 else 1.2
    elif tanks >= 2 and want_tank:
        score -= 1.6
    elif tanks >= 1 and want_tank:
        score -= 0.4

    if ranged == 0 and want_ranged:
        score += 1.4
    elif ranged >= 2 and want_ranged and CD.CASSI_AND_ISSAC not in mine:
        score -= 0.9

    if want_support:
        if tanks == 0:
            score -= 3.0
        elif support:
            score -= 4.0
        elif slots_left > 1:
            score -= 1.2          # healer is a last-pick luxury

    if "gold" in tags and features.get("gold", 0.0) < 0.5:
        score -= 1.4
    if "gem" in tags and features.get("gem", 0.0) < 0.4:
        score -= 0.6
    if "heal" in tags and features.get("heal", 0.0) < 0.4:
        score -= 0.8

    stunners = _count(have_tags, "stun")
    if "stun" in tags and stunners >= 2:
        score -= 0.9

    for a, b in OVERLAP:
        if (d == b and a in mine) or (d == a and b in mine):
            score -= 1.5

    if CT.MARCELLA in enemy_bodies:
        if "stun" in tags:
            score -= 0.6          # stuns still clear camps; just don't stack them
        if "gem" in tags or "burst" in tags:
            score += 0.4          # contest her tributes / out-damage the immunity
        if d == CD.MARCELLA:
            score += 0.3

    if len(PICKS[d]) == 2:
        score += 1.4              # extra body (and a tank+ranged pair)
        if n <= 3:
            score += 0.8

    if slots_left == 1:
        if tanks == 0 and not want_tank:
            score -= 2.8
        if ranged == 0 and not want_ranged:
            score -= 1.6
        if tanks and want_tank:
            score -= 0.8
    return score


def choose_pick(mine, enemy, n, features=None):
    """Next ChampionDraft to pick, or None.

    Scores every legal remaining pick by: base strength, map tags, role coverage
    (need a tank and a ranged, don't triple-stack either), anti-synergy, and a
    small counter to enemy Marcella. Both teams may pick the same champion, so
    the enemy list only counters, never denies.
    """
    if len(mine) >= n:
        return None
    for name in FORCED:
        d = getattr(CD, name)
        if d not in mine:
            return d
    bodies = sum(len(PICKS[d]) for d in mine)
    enemy_bodies = set()
    for d in enemy:
        enemy_bodies.update(PICKS.get(d, ()))
    best, best_score = None, None
    for d in DRAFT_PLAN:
        if d in mine or bodies + len(PICKS[d]) > MAX_BODIES:
            continue
        score = _score_pick(d, mine, enemy_bodies, n, features)
        if best_score is None or score > best_score:
            best, best_score = d, score
    return best
