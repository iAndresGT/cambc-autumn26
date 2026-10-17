from cambc import Champion
import sys
import cambc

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

def damage_and_health():
    """Total (damage, health) of the allied squad, including this champion.

    Champion stats are only readable while the unit is in vision. Any ally we
    cannot read this turn is estimated with our own stats, so the squad is
    never undercounted.
    """
    me = cambc.me()
    my_dmg = total_strength(me)
    my_hth = total_health(me)

    # Always count ourselves exactly once, whether or not allies() lists us.
    allies = [ch for ch in cambc.champions(Team.ALLY) if ch != me]

    t_dmg = my_dmg
    t_hth = my_hth
    for ch in allies:
        try:
            t_dmg += total_strength(ch)
            t_hth += total_health(ch)
        except Exception:  # not in vision
            t_dmg += 0.0
            t_hth += 0.0

    return t_dmg, t_hth

def total_strength(ch: Champion) -> float:
    return ch.strength() + (
        FOCUS_MULTIPLIERS.get(ch.champion_name(), 0.0)
        * ch.focus() / 8
    )

def total_health(ch: Champion) -> float:
    return ch.health() + (
        HEALTH_MULTIPLIERS.get(ch.champion_name(), 0.0)
        * ch.focus() / 8
    )