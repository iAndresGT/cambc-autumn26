"""Generic squad champion: what it buys (BUILD) and whether it buys in the field.

Every champion class subclasses ChampionBot; a champion with special behaviour
overrides play_turn() or move_towards() in its own file.
"""
import cambc
from cambc import game_map
from bots.camp_fight import (
    SquadState, report_dead, focused_camp, blocked_tiles, approach_goals, step_towards,
)
from bots.common import MILESTONES_BYTE, SQUAD, BUILD, init_squad
import bots.helper as helper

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
    return step_towards(me, blocked, goals)   # dashes only for champions in DASHERS


class ChampionBot:
    def __init__(self):
        # The squad is NOT computed here: the bot is built during the draft,
        # before the final picks exist. play_turn() calls init_squad().
        self.squad = SquadState()
        self.bought_emblem = False

    def move_towards(self, target):
        return move_towards(target)

    def play_turn(self):
        init_squad()
        me = cambc.me()
        name = me.champion_name()
        if name not in SQUAD or name not in BUILD:
            return                              # a champion outside the roster idles
        report_dead(not me.is_alive())
        helper.observe_allies()
        st = self.squad
        st.begin_turn(me)
        if not me.is_alive() or me.is_recalling():
            return

        cfg = BUILD[name]
        bit = 1 << SQUAD.index(name)
        at_home = game_map.spawn_region(Team.ALLY).is_set(me.position())

        # Buy the shards once. Field buyers (Tavi) mark their own milestone here;
        # the others get it from on_capture_complete().
        if not self.bought_emblem and me.gold_count() >= 150 and (cfg["field"] or at_home):
            if st.try_buy(me, cfg["item"], 5):
                self.bought_emblem = True
                if cfg["field"]:
                    cambc.shared_memory[MILESTONES_BYTE] |= bit

        # Carrying enough gems for the danger around: walk to an altar and tribute
        if st.save_gems(me):
            return

        # Milestone recall: go home once to buy. Never while holding the capturer
        # role (the capture would be lost).
        if not cfg["field"]:
            done = bool(cambc.shared_memory[MILESTONES_BYTE] & bit)
            if (done and not self.bought_emblem and not at_home and not st.is_capturer()
                    and cambc.round_number() >= st.buy_retry_round):
                st.start_recall(me)
                return

        st.squad_turn(me, self.move_towards)
