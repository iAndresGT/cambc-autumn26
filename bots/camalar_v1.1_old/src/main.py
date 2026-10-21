"""Dispatch draft and gameplay; a failed turn is logged and still yields.

Every champion in bots/roster.py plays through ChampionBot. To give one special
behaviour, subclass ChampionBot and register it in OVERRIDES.
"""
import cambc
import drafting.draft as draft
from bots import roster
from bots.champion import ChampionBot

roster.validate()

OVERRIDES = {}      # ChampionType -> ChampionBot subclass


def main():
    bots = {ct: OVERRIDES.get(ct, ChampionBot)() for ct in roster.SPECS}
    while True:
        try:
            if cambc.is_draft():
                draft.play()
            else:
                bot = bots.get(cambc.me().champion_name())
                if bot is not None:
                    bot.play_turn()
        except Exception as error:
            print(f"bot error: {error}", flush=True)
            try:
                import traceback
                print(f"  round {cambc.round_number()} champion "
                      f"{cambc.ChampionType.to_string(cambc.me().champion_name())}\n"
                      f"{traceback.format_exc()}", flush=True)
            except Exception:
                pass

        cambc.end_turn()


if __name__ == "__main__":
    main()
