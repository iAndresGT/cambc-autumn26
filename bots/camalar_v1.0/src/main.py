"""Dispatch draft and gameplay; a failed turn is logged and still yields."""
import cambc
import drafting.draft as draft
from bots.champs.ryth import Ryth
from bots.champs.tavi import Tavi
from bots.champs.vendetta import Vendetta
from bots.champs.cassi import Cassi
from bots.champs.issac import Issac
from bots.champs.stellar import Stellar
from bots.champs.ren import Ren
from bots.champs.vesper_vale import Vesper_vale
from bots.champs.prism import Prism
from bots.champs.marcella import Marcella
from bots.champs.willow import Willow
from bots.champs.varg import Varg

CT = cambc.ChampionType

# champion_name() -> bot class
BOT_CLASSES = {
    CT.RYTH: Ryth,
    CT.TAVI: Tavi,
    CT.VENDETTA: Vendetta,
    CT.CASSI: Cassi,
    CT.ISSAC: Issac,
    CT.STELLAR: Stellar,
    CT.REN: Ren,
    CT.VESPER_VALE: Vesper_vale,
    CT.PRISM: Prism,
    CT.MARCELLA: Marcella,
    CT.WILLOW: Willow,
    CT.VARG: Varg,
}


def main():
    bots = {name: cls() for name, cls in BOT_CLASSES.items()}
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
