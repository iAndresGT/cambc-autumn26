"""Generic squad champion: purchases builds incrementally and coordinates recalls.

Every champion class subclasses ChampionBot; a champion with special behaviour
overrides play_turn() or move_towards() in its own file.
"""
import cambc
from cambc import game_map
from bots.camp_fight import (
    SquadState, report_dead, focused_camp, blocked_tiles, approach_goals, step_towards,
)
from bots.common import SQUAD, init_squad, new_turn
import bots.builds as builds
from bots.builds import BUILDS
import bots.helper as helper
import bots.abilities as plan
import bots.prof as prof
import bots.fastsdk as fastsdk
import bots.hunt as hunt          # no import cycle: hunt imports camp_fight/helper/common, never champion

try:
    import _cambc as _bc
except Exception:      # private module: never let it break every turn
    _bc = None

fastsdk.install()
Team = cambc.Team
_bushes = None   # cached once per match (map never changes)


def _get_bushes():
    """Return the bush Bitboard (cached, map is static)."""
    global _bushes
    if _bushes is None:
        _bushes = game_map.bushes()
    return _bushes


def try_place_bush_ward(me):
    """If standing on a bush tile and the ward is ready, place/move the ward.

    If an ally already placed a ward on our exact position, pick a free neighboring
    bush tile within placement range so there is no collision.
    """
    if me.ward_cooldown() > 0:
        return
    pos = me.position()
    bushes = _get_bushes()
    if not bushes.is_set(pos):
        return

    my_wards = me.ward_positions()
    my_ward_pos = my_wards[0] if my_wards else None

    # Visible ally ward tiles excluding our own ward
    try:
        other_ally_wards = _bc.ally_ward_occupancy()
    except Exception:
        other_ally_wards = cambc.Bitboard()
    if my_ward_pos is not None:
        other_ally_wards.set(my_ward_pos, False)

    target_tile = None
    if not other_ally_wards.is_set(pos):
        target_tile = pos
    else:
        # Our tile is taken by an ally's ward: find a free nearby bush tile within range 2
        free_bushes = (me.ward_placement_tiles() & bushes) & ~other_ally_wards
        if not free_bushes.is_empty():
            target_tile = min(free_bushes.positions(), key=lambda p: pos.chebyshev_distance(p))

    if target_tile is None or target_tile == my_ward_pos:
        return

    try:
        me.place_ward(target_tile)
        helper.log(f"PLACED/MOVED WARD to {target_tile} (was {my_ward_pos})")
    except Exception as error:
        helper.log(f"place_ward at {target_tile} error: {error}")


def move_towards(target):
    me = cambc.me()
    if not me.can_move():
        return False
    focus = focused_camp(target)
    aim = focus.position() if focus is not None else target
    blocked = blocked_tiles(target)
    goals = approach_goals(aim, me, blocked)
    if goals.is_empty():
        return False
    r = step_towards(me, blocked, goals, key=("mv", aim.x, aim.y))
    return r   # dashes only for champions in DASHERS


class ChampionBot:
    def __init__(self):
        # The squad is NOT computed here: the bot is built during the draft,
        # before the final picks exist. play_turn() calls init_squad().
        self.squad = SquadState()
        self.was_submitting = False

    def move_towards(self, target):
        return move_towards(target)

    def play_turn(self):
        prof.begin()
        new_turn()
        init_squad()
        me = cambc.me()
        name = me.champion_name()
        if name not in SQUAD or name not in BUILDS:
            return                              # a champion outside the roster idles
        report_dead(not me.is_alive())
        if not me.is_alive():
            hunt.on_dead()                      # no stale help call / AWAY state from a corpse
        prof.mark("start")
        helper.observe_allies()
        prof.mark("observe_allies")
        st = self.squad
        st.begin_turn(me)
        prof.mark("begin_turn")

        cfg = BUILDS[name]
        is_alive = me.is_alive()
        at_home = is_alive and game_map.spawn_region(Team.ALLY).is_set(me.position())

        # ------------------------------------------------------------- Purchases
        # Tavi buys anywhere; others buy at spawn or while dead.
        # Buys shards granularly (costing 30g each) towards the current target emblem.
        can_shop = cfg["field"] or at_home or not is_alive
        if can_shop:
            while me.gold_count() >= 30:
                target = builds.get_next_purchase(me)
                if target is None:
                    break
                shard, needed = target
                affordable = me.gold_count() // 30
                to_buy = min(needed, affordable)
                if to_buy <= 0 or not me.can_buy(shard, to_buy):
                    break
                try:
                    me.buy(shard, to_buy)
                    helper.stats_changed()
                    helper.log(f"bought {to_buy}x shard {shard}")
                except Exception as error:
                    helper.log("buy failed", shard, to_buy, error)
                    break

        if (at_home or not is_alive) and plan.want_altar_lock(me):
            try:
                me.buy(cambc.ConsumableType.ALTAR_LOCK)
            except Exception as error:
                helper.log("altar lock buy failed", error)

        if not is_alive or me.is_recalling():
            return

        # Track tribute completion
        submitting_now = me.is_submitting_gems()
        just_tributed = self.was_submitting and not submitting_now and me.gem_count() == 0
        self.was_submitting = submitting_now

        # Enemy champions around (fight / retreat / join a hunt): overrides the camp turn.
        # Never interrupts a tribute in progress (checked inside hunt_turn).
        prof.mark("purchases")
        if hunt.hunt_turn(me, st):
            try_place_bush_ward(me)
            prof.mark("hunt_turn(acted)")
            return
        prof.mark("hunt_turn")

        plan.try_heal(me)                       # Willow: heals walk-compatibly, any time

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if st.save_gems(me):
            try_place_bush_ward(me)
            prof.mark("save_gems(acted)")
            return
        prof.mark("save_gems")

        # ------------------------------------------------------- Recall policies
        # Tavi never needs to recall to buy. Others recall when safe:
        # 1. Post-tribute recall (soft cap: >= 150g right after banking gems)
        # 2. Hard-cap recall (>= 300g without buying, to avoid hoarding unspent gold)
        if not cfg["field"] and not at_home and not st.is_capturer():
            gold = me.gold_count()
            should_recall = False
            if just_tributed and gold >= 150:
                should_recall = True
            elif gold >= 300:
                should_recall = True

            if should_recall and st.safe_recall(me):
                return

        st.squad_turn(me, self.move_towards)
        prof.mark("squad_turn")

        # Ward: always place on the current tile if it's a bush and cooldown ready.
        # Called after movement so the ward lands on the tile we just moved to.
        try_place_bush_ward(me)
        prof.mark("ward")
