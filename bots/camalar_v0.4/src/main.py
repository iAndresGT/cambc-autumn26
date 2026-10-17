"""Dispatch draft and gameplay; a failed turn is logged and still yields."""
import cambc
import drafting.draft as draft
from bots.ryth import Ryth
from bots.tavi import Tavi
from bots.vendetta import Vendetta


def main():
    ryth = Ryth()
    tavi = Tavi()
    vendetta = Vendetta()
    while True:
        try:
            if cambc.is_draft():
                draft.play()
            else:
                me = cambc.me()
                if me.champion_name() == cambc.ChampionType.RYTH:   
                    ryth.play_turn()
                elif me.champion_name() == cambc.ChampionType.TAVI:   
                    tavi.play_turn()
                elif me.champion_name() == cambc.ChampionType.VENDETTA:   
                    vendetta.play_turn()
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
