"""Ryth: melee tank and stunner, follows the squad plan and captures."""
import cambc
from cambc import game_map
from bots.camp_fight import (
    SquadState, report_dead, focused_camp, blocked_tiles, approach_goals,
    safe_move,
)
from bots.common import MILESTONES_BYTE, SQUAD

import bots.helper as helper

Team = cambc.Team

CHAMPION_DAMAGE = 68.8
CHAMPION_HEALTH = 1200


def move_towards(target):
    me = cambc.me()
    if not me.can_move():
        return False

    focus = focused_camp(target)
    aim_pos = focus.position() if focus is not None else target

    blocked = blocked_tiles(target)
    goals = approach_goals(aim_pos, me, blocked)
    if goals.is_empty():
        return False

    field = cambc.DistanceField()
    field.compute(blocked, goals, cambc.Bitboard())
    direction = field.next_move_from(me.position())
    if direction is None:
        return False
    return safe_move(me, direction)


class Ryth:
    def __init__(self):
        self.squad = SquadState()
        self.bought_emblem = False

    def play_turn(self):
        me = cambc.me()

        report_dead(not me.is_alive())
        helper.observe_allies()
        st = self.squad
        st.begin_turn(me)

        if not me.is_alive() or me.is_recalling():
            return

        at_home = game_map.spawn_region(Team.ALLY).is_set(me.position())

        # Buy 5 Health shards at spawn once, then never buy or recall again
        if at_home and not self.bought_emblem and me.gold_count() >= 150:
            if st.try_buy(me, cambc.ItemType.POWER_SHARD_OF_HEALTH, 5):
                self.bought_emblem = True

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if st.save_gems(me):
            return

        # Milestone recall: recall to base once when 150g is reached to buy Jungle Emblem.
        # Never while holding the capturer role (the capture would be lost).
        milestones = cambc.shared_memory[MILESTONES_BYTE]
        ryth_done = bool(milestones & (1 << SQUAD.index(cambc.ChampionType.RYTH)))
        if (ryth_done and not self.bought_emblem and not at_home and not st.is_capturer()
                and cambc.round_number() >= st.buy_retry_round):
            st.start_recall(me)
            return

        st.squad_turn(me, move_towards)
