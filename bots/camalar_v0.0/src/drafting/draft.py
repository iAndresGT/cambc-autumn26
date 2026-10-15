import cambc
import sys
from randomness import below

PRIORITY = [
    cambc.ChampionDraft.RYTH,
    cambc.ChampionDraft.TAVI,
    cambc.ChampionDraft.VENDETTA,
    cambc.ChampionDraft.CASSI_AND_ISSAC,
    cambc.ChampionDraft.STELLAR
]

def log(*args):
    # flush=True por si la salida se bufferiza y se pierde al terminar el turno
    print("[draft]", *args, flush=True)
    print("[draft-err]", *args, file=sys.stderr, flush=True)    

def play():
    
    #Choose the desired champs
    n = cambc.draft.team_size()
    mine = cambc.draft.current_draft(cambc.Team.ALLY)

    picked_this_turn = False

    # Draft memory starts at byte zero and is copied to each champion.
    cambc.draft_memory.submit(b"hello world")
    for champ in PRIORITY[:n]:
            if champ not in mine:
                cambc.draft.pick(champ)
                log("Elegido", cambc.ChampionDraft.to_string(champ))
                picked_this_turn = True
                break
