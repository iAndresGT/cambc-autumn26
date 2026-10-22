"""THE one file to edit when changing the team.

Everything champion-specific (builds, stat weights, retreat thresholds, capture
order, dash behaviour, draft rosters) lives in SPECS / PLAN_A / PLAN_B below.
common.py, helper.py, builds.py, camp_fight.py, hunt.py, main.py and draft.py
all derive their tables from here.

  * swap a champion in/out of the team  -> edit PLAN_A / PLAN_B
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
    heal_mult=0.0,       # ally heal per cast, x Focus (Willow 3.0): used by the camp fight model
    shield_mult=0.0,     # self shield per cast, x Focus (Varg 2.5, Heart of Ruin 1.5)
    stun_cast=0,         # 0 none, 1 single-target stun, 2 area stun (camp fight model)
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
        dmg_mult=2.0, hp_mult=0.4, retreat_frac=0.5, panic_frac=0.5, capture_rank=90, stun_cast=1,
        role="ranged", tags=("burst", "stun")),
    CT.ISSAC: Spec(
        (S.DURABILITY_HP, S.POWER_STR, S.MONSTER_STR, S.JUNGLE_HP,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        hp_mult=0.7, retreat_frac=0.5, panic_frac=0.5, capture_rank=30,
        travel_dash=True, role="tank", tags=("tank",)),
    CT.RYTH: Spec(
        (S.DURABILITY_HP, S.TREASURE_HP, S.POWER_HP, S.JUNGLE_HP,
         S.MONSTER_HP, S.HOME_HP, S.BRUISER_HP), S.POWER_HP,
        dmg_mult=1.0, hp_mult=1.0, capture_rank=50, aggro_bias=0.25, stun_cast=2,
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
        dmg_mult=2.5, capture_rank=70, stun_cast=1,
        role="ranged", tags=("stun", "aoe", "burst")),
    CT.MARCELLA: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=2.0, capture_rank=35, gem_capture=True, stun_cast=1,
        role="tank", tags=("tank", "gem")),
    CT.WILLOW: Spec(
        (S.DURABILITY_HP, S.POWER_HP, S.JUNGLE_HP, S.TREASURE_HP,
         S.MONSTER_STR, S.HOME_HP), S.POWER_HP,
        hp_mult=12.0, heal_mult=3.0, capture_rank=85, role="support", tags=("heal",)),  # heal 3xF
    CT.REN: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_HP, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=1.25, hp_mult=0.2, capture_rank=10, travel_dash=True, aggro_bias=0.0, stun_cast=1,
        role="tank", tags=("stun", "tank")),
    CT.VARG: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        hp_mult=10.0, shield_mult=2.5, capture_rank=56, splash=True,               # shield 2.5xF
        role="tank", tags=("aoe", "shield", "tank")),
    CT.TAVI: Spec(
        (S.POWER_STR, S.TREASURE_STR, S.MONSTER_STR, S.DURABILITY_HP,
         S.JUNGLE_HP, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        field_shop=True, stun_cast=1, dmg_mult=1.4, hp_mult=0.3, capture_rank=40,   # slot 1 is 1.4xF (rules)
        role="ranged", tags=("stun", "burst")),
    CT.HEART_OF_RUIN: Spec(
        (S.JUNGLE_HP, S.POWER_STR, S.DURABILITY_HP, S.MONSTER_STR,
         S.TREASURE_STR, S.HOME_HP, S.BRUISER_STR), S.POWER_STR,
        dmg_mult=1.75, hp_mult=6.0, shield_mult=1.5, stun_cast=2, retreat_frac=0.2, panic_frac=0.15,   # shield 1.5xF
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

# FIXED rosters (no scoring): the draft takes the first free entry of one of them, chosen once from
# the map (see plan_for). PLAN_A is the normal roster; PLAN_B is for maps whose loot sits on islands
# only dashers can reach (four dashers, so a strike pair can leave the squad, plus a burst filler).
PLAN_A = [CD.HEART_OF_RUIN, CD.VESPER_VALE, CD.RYTH, CD.MARCELLA, CD.VENDETTA]
PLAN_B = [CD.REN, CD.VENDETTA, CD.HEART_OF_RUIN, CD.VESPER_VALE, CD.STELLAR]
PLAN_B_ISLAND_FRAC = 0.25      # share of the map's loot on dash-only islands that switches to PLAN_B

# Squad index order: plan order first, then anything else. Every bot instance must agree on it.
PICK_ORDER = PLAN_A + [d for d in PLAN_B if d not in PLAN_A] + [d for d in PICKS if d not in PLAN_A + PLAN_B]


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
    assert set(PLAN_A) <= set(PICKS), "PLAN_A has unknown picks"
    assert set(PLAN_B) <= set(PICKS), "PLAN_B has unknown picks"


def spec(name):
    """Spec of a champion type (a neutral one for unknown types)."""
    return SPECS.get(name) or _NEUTRAL


_NEUTRAL = Spec((S.POWER_STR,), S.POWER_STR)


# ----------------------------------------------------------- derived tables

def draft_roster():
    return [(d, PICKS[d]) for d in PICK_ORDER]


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


def plan_for(island_frac):
    return PLAN_B if island_frac >= PLAN_B_ISLAND_FRAC else PLAN_A


def choose_pick(mine, n, plan=PLAN_A):
    """Next ChampionDraft of the plan that is still free and fits the 6-body limit, or None."""
    if len(mine) >= n:
        return None
    bodies = sum(len(PICKS[d]) for d in mine)
    for d in plan:
        if d not in mine and bodies + len(PICKS[d]) <= MAX_BODIES:
            return d
    return None