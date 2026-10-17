"""Tavi: ranged spellcaster and remote shopper, follows the squad plan and captures."""
import cambc
from bots.camp_fight import (
    SquadState, report_dead, focused_camp, blocked_tiles, approach_goals,
    safe_move,
)
from bots.common import MILESTONES_BYTE, SQUAD

import bots.helper as helper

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


class Tavi:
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

        # Buy 5 Strength shards in the field once, mark milestone, then never buy or recall again.
        # (on_capture_complete never buys: this is the only purchase.)
        if not self.bought_emblem and me.gold_count() >= 150:
            if st.try_buy(me, cambc.ItemType.POWER_SHARD_OF_STRENGTH, 5):
                self.bought_emblem = True
                cambc.shared_memory[MILESTONES_BYTE] |= (1 << SQUAD.index(cambc.ChampionType.TAVI))

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if st.save_gems(me):
            return

        st.squad_turn(me, move_towards)
