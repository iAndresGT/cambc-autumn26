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
import bots.hunt as hunt          # no import cycle: hunt imports camp_fight/helper/common, never champion

Team = cambc.Team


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
        new_turn()
        init_squad()
        me = cambc.me()
        name = me.champion_name()
        if name not in SQUAD or name not in BUILDS:
            return                              # a champion outside the roster idles
        report_dead(not me.is_alive())
        if not me.is_alive():
            hunt.on_dead()                      # no stale help call / AWAY state from a corpse
        helper.observe_allies()
        st = self.squad
        st.begin_turn(me)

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

        if not is_alive or me.is_recalling():
            return

        # Track tribute completion
        submitting_now = me.is_submitting_gems()
        just_tributed = self.was_submitting and not submitting_now and me.gem_count() == 0
        self.was_submitting = submitting_now

        # Enemy champions around (fight / retreat / join a hunt): overrides the camp turn.
        # Never interrupts a tribute in progress (checked inside hunt_turn).
        if hunt.hunt_turn(me, st):
            return

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if st.save_gems(me):
            return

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