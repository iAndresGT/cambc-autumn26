"""Dispatch draft and gameplay; a failed turn is logged and still yields.

Every champion in bots/roster.py plays through ChampionBot. To give one special
behaviour, subclass ChampionBot and register it in OVERRIDES.

Imports are LAZY on purpose: the draft turn only needs drafting.draft + roster, and importing
(and instantiating) the whole gameplay stack there burns fuel before the first BFS.
"""
import cambc

OVERRIDES = {}      # ChampionType -> ChampionBot subclass


def _make_bots():
    from bots import roster
    from bots.champion import ChampionBot
    roster.validate()
    return {ct: OVERRIDES.get(ct, ChampionBot)() for ct in roster.SPECS}


def main():
    bots = None
    validated = False
    while True:
        try:
            if cambc.is_draft():
                import drafting.draft as draft
                if not validated:
                    from bots import roster
                    roster.validate()
                    validated = True
                draft.play()
            else:
                if bots is None:
                    bots = _make_bots()
                bot = bots.get(cambc.me().champion_name())
                if bot is not None:
                    bot.play_turn()
        except Exception as error:
            print(f"bot error: {error}", flush=True)
            try:
                import traceback
                print(f"  round {cambc.round_number()}\n{traceback.format_exc()}", flush=True)
            except Exception:
                pass

        cambc.end_turn()


if __name__ == "__main__":
    main()