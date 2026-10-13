import cambc
from randomness import below

# ---------------------------------------------------------------
# Variables globales: parte ESTÁTICA del mapa
# ---------------------------------------------------------------
MAP_LOADED = False

WIDTH = 0
HEIGHT = 0
SYMMETRY = None

WALLS = None          # Bitboard
HOLES = None          # Bitboard
BUSHES = None         # Bitboard
ALTARS = None         # Bitboard
BLOCKED = None        # walls | holes | altars (terreno que bloquea el paso)

SPAWN_ALLY = None     # Bitboard
SPAWN_ENEMY = None    # Bitboard

ALTAR_POSITIONS = []  # lista de Vec2
CAMP_GROUPS = []      # lista de dicts, ver loadMap()


def loadMap():
    """Carga una sola vez toda la parte estática del mapa en globales."""
    global MAP_LOADED, WIDTH, HEIGHT, SYMMETRY
    global WALLS, HOLES, BUSHES, ALTARS, BLOCKED
    global SPAWN_ALLY, SPAWN_ENEMY, ALTAR_POSITIONS, CAMP_GROUPS

    if MAP_LOADED:
        return

    gm = cambc.game_map

    WIDTH = gm.width()
    HEIGHT = gm.height()
    SYMMETRY = gm.symmetry()

    # copy() para tener nuestras propias copias, independientes de la caché
    WALLS = gm.walls().copy()
    HOLES = gm.holes().copy()
    BUSHES = gm.bushes().copy()
    ALTARS = gm.altars().copy()
    BLOCKED = WALLS | HOLES | ALTARS

    ally = cambc.Team.ALLY
    enemy = cambc.Team.opponent(ally)
    SPAWN_ALLY = gm.spawn_region(ally).copy()
    SPAWN_ENEMY = gm.spawn_region(enemy).copy()

    ALTAR_POSITIONS = ALTARS.positions()
    
    CAMP_GROUPS = []
    for index, group in enumerate(gm.camp_groups()):
        camps = []
        for camp in group.camps():
            camps.append({
                "kind": camp.kind(),
                "spawn": camp.spawn_position(),  # NO position(): puede fallar si no es visible
                "range": camp.attack_range(),
            })
        CAMP_GROUPS.append({
            "id": index,
            "camps": camps,
            "tiles": group.spawn_tiles().copy(),
            "gems": group.gem_value(),
            "gold": group.gold_value(),
            "respawn": group.max_respawn_timer(),
        })

    MAP_LOADED = True


def play():
    # Lo primero de todo: cargar el mapa estático.
    loadMap()

    # Choose randomly from the champions our team has not picked.
    chosen = cambc.draft.current_draft(cambc.Team.ALLY)
    available = [pick for pick in range(11) if pick not in chosen]  # Released champions only.

    # Draft memory starts at byte zero and is copied to each champion.
    cambc.draft_memory.submit(b"hello world")
    cambc.draft.pick(available[below(len(available))])