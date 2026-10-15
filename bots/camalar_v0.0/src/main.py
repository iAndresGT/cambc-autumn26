"""Dispatch draft and gameplay; a failed turn is logged and still yields."""
import cambc
import drafting.draft as draft
from bots.ryth import Ryth


def main():
    ryth = Ryth()
    while True:
        try:
            if cambc.is_draft():
                draft.play()
            else:
                me = cambc.me()
                if me.champion_name() == cambc.ChampionType.RYTH:   
                    ryth.play_turn()
                else:
                    pass
        except Exception as error:
            print(f"bot error: {error}", flush=True)

        cambc.end_turn()


if __name__ == "__main__":
    main()
