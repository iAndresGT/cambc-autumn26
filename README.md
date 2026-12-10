# Cambridge Battlecode · Autumn '26 — `camalar`

Código de nuestro equipo **Camalares** para el torneo **Cambridge Battlecode (CAMBC) Autumn '26** (`cambc2026a`), escrito en **Python**. El repositorio contiene los bots de la serie `camalar`, junto con las herramientas que usamos para evaluarlos, afinar sus parámetros y depurar partidas.

> Versión actual del bot: **`bots/camalar_v1.2`** · SDK `cambc` **3.0.4**

---

## Índice

- [Sobre el juego](#sobre-el-juego)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Requisitos](#requisitos)
- [Uso rápido](#uso-rápido)
- [Arquitectura del bot `camalar`](#arquitectura-del-bot-camalar)
- [Herramientas de evaluación](#herramientas-de-evaluación)
  - [`harness.py` — A/B entre dos bots](#harnesspy--ab-entre-dos-bots)
  - [`report.py` — informe HTML](#reportpy--informe-html)
  - [`tune.py` — ajuste automático de constantes](#tunepy--ajuste-automático-de-constantes)
  - [`ver_logs.py` — logs de un replay](#ver_logspy--logs-de-un-replay)
- [Historial de versiones](#historial-de-versiones)
- [Documentación incluida](#documentación-incluida)
- [Autores](#autores)

---

## Sobre el juego

Cada equipo controla un grupo de **campeones** (entre 3 y 5 según el mapa) que deben limpiar **campamentos** de monstruos repartidos por un mapa en cuadrícula (de 30×30 a 100×100).

- Al derrotar un campamento y **capturar** su región se obtienen **gemas** y **oro**.
- Las **gemas** son el objetivo: se llevan a un **altar** y se *tributan* para puntuar.
- El **oro** se gasta en la tile de aparición (spawn) para comprar objetos (*shards*, emblemas, consumibles) que mejoran a los campeones.
- **Victoria:** el primer equipo en tributar **1.000 gemas** gana al instante. Si se llega a la ronda 2.000, desempatan: gemas tributadas → oro total ganado → kills de campeones → gana el equipo B.

La partida empieza con una **fase de draft**: ambos equipos eligen campeones a la vez, con el mapa completamente visible y combustible (*fuel*) extra para planificar. El draft puede dejar un plan de apertura en una **memoria compartida de 1.024 bytes** que los bots leerán después. Durante la partida, los campeones del mismo equipo solo se comunican mediante una pequeña memoria compartida.

Las reglas completas están en [`GameRules.md`](GameRules.md).

---

## Estructura del repositorio

```
.
├── bots/
│   ├── camalar_v1.2/          # Bot actual (el más reciente)
│   ├── camalar_v1.1/ v1.0/    # Versiones anteriores
│   ├── camalar_v1.1_old/
│   ├── camalar_v0.7_wards/    # Variante con wards (base para pruebas de tuning)
│   ├── Sprint_1/              # Historial del primer sprint (v0.0 … v0.7, etc.)
│   ├── starter-python/        # Plantilla oficial de partida
│   ├── nothing/               # Bot que no hace nada (oponente de pruebas)
│   └── cambc/                 # Stubs/SDK de Python para autocompletado
├── maps/                      # Mapas del torneo (*.map26a)
├── sdk/                       # SDKs oficiales (python, cpp, rust, ocaml) y plantillas
├── cmake/                     # Configuración de build para el SDK de C++
├── harness.py                 # Evaluación A/B en muchos mapas, por ambos lados
├── report.py                  # Genera un informe HTML a partir de los resultados
├── tune.py                    # Ajuste automático de constantes (screen/climb/validate)
├── ver_logs.py                # Extrae los logs de cada equipo de un replay
├── params.json                # Constantes ajustables y sus rangos
├── cambc.toml                 # Configuración del proyecto (SDK 3.0.4, Python)
├── GameRules.md               # Reglas del juego
└── BotAPIPython.md            # Referencia de la API de Python
```

Los directorios `replays/`, `matches/`, `results/`, `logs/` y los ficheros `tune_*` se generan al ejecutar y están en `.gitignore`.

---

## Requisitos

- **Python 3.10+**
- La **CLI `cambc`** del torneo, disponible en el `PATH` (la usan `harness.py` y `tune.py` internamente).
- Solo librería estándar para `harness.py`, `report.py`, `tune.py` y `ver_logs.py`; no hay dependencias que instalar.

---

## Uso rápido

Todos los comandos se ejecutan desde la raíz del proyecto (donde viven `bots/` y `maps/`).

```bash
# Enfrentar dos bots en un mapa y guardar el replay
cambc run camalar_v1.2 starter-python --map 00fragment -o matches/prueba

# Ver los logs de la última partida
python ver_logs.py
```

El nombre del bot es el de su carpeta dentro de `bots/`. Cada bot tiene la forma `src/main.py` + módulos auxiliares y un `pyrightconfig.json` para el editor.

---

## Arquitectura del bot `camalar`

`camalar` es un bot cooperativo: todos los campeones comparten un único plan que se coordina a través de la memoria compartida del equipo. El código de `bots/camalar_v1.2/src/` se organiza así:

| Módulo | Responsabilidad |
| --- | --- |
| `main.py` | Punto de entrada. Distingue draft y partida, instancia un `ChampionBot` por campeón y captura errores para que un turno fallido siempre termine (`end_turn`). Los imports son *lazy* para no gastar fuel en el draft. |
| `drafting/draft.py` | Elección de campeones y construcción de las tablas de destinos (puntuación de campamentos por oro, valor y cúmulos de gemas, uso de simetría del mapa). Escribe el plan en la memoria del draft. |
| `drafting/lookup_codec.py` | Codificación/decodificación de esas tablas en el formato binario de 1.024 bytes. |
| `bots/roster.py` | **Archivo central a editar para cambiar el equipo:** especificaciones por campeón (builds, umbrales de retirada, orden de captura, uso de dash…) y planes de draft `PLAN_A` / `PLAN_B`. |
| `bots/champion.py` | Clase `ChampionBot`: ciclo de turno común a todos los campeones. |
| `bots/camp_fight.py` | Limpieza y captura coordinada de campamentos. Un **líder** (campeón vivo y sincronizado con menor índice) elige el objetivo y los demás lo leen de la memoria compartida. |
| `bots/hunt.py` | Caza de campeones enemigos: decide pelear o retirarse con una comparación de poder estilo Lanchester (`daño por turno × vida total`), con umbrales que cambian según las gemas que cargue cada bando. |
| `bots/fightmodel.py` | Modelo puro de combate escuadra-vs-campamento (curas, escudos, stuns, emblemas). |
| `bots/helper.py` | Utilidades de decisión: tributo, guardado de gemas, recall, estimaciones de peligro. |
| `bots/abilities.py` | Uso de habilidades de los campeones. |
| `bots/builds.py` | Compras en spawn (shards y emblemas) según el rol del campeón. |
| `bots/dashmap.py` | Geometría de *dash*: detecta agujeros de un tile que se pueden cruzar para abrir rutas nuevas. |
| `bots/common.py` | Constantes y mapa de la memoria compartida (bytes de objetivo, captura, muertes, replan…), campos de distancia y movimiento seguro. |
| `bots/fastsdk.py`, `bots/prof.py`, `bots/shards.py` | Envoltorios rápidos del SDK, perfilado de fuel y catálogo de shards. |


---

## Herramientas de evaluación

Las partidas son **deterministas** (la aleatoriedad se siembra desde el spawn), por lo que repetir un mapa/lado da el mismo resultado: para reducir el intervalo de confianza hacen falta **más mapas**, no más repeticiones. Se juega siempre por **ambos lados**, porque el equipo B gana los empates totales y el equipo que empieza alterna cada ronda.

### `harness.py` — A/B entre dos bots

Juega un *candidato* contra una *línea base* en muchos mapas y por ambos lados, y recoge estadísticas (gemas, kills, muertes, oro, daño, limpiezas de campamentos, fuel agotado, líneas de log propias del bot…).

```bash
# Un solo partido, con análisis
python harness.py --candidate camalar_v1.2 --baseline camalar_v1.1 --probe

# Todos los mapas, ambos lados, 4 procesos
python harness.py --candidate camalar_v1.2 --baseline camalar_v1.1 --workers 4
```

Opciones principales: `--maps` (por defecto `all`), `--out` (por defecto `results`), `--workers`, `--rounds`, `--timeout`, `--debug` (en lugar de `--release`) y `--extra` para pasar argumentos a `cambc`.

### `report.py` — informe HTML

Convierte el `summary.csv` generado por el harness en un único HTML autocontenido (SVG inline, sin dependencias externas, con modo claro y oscuro). Si existen `gems_over_time.csv` o `progression.json` junto al CSV, añade la curva de gemas y la evolución de mejoras por partido.

```bash
python report.py results/<ejecucion>/summary.csv
python report.py results/<ejecucion>/summary.csv -o informe.html --title "v1.2 vs v1.1"
```

### `tune.py` — ajuste automático de constantes

Ajusta las constantes numéricas de un bot jugando contra un oponente fijo. Nunca modifica el bot original: cada prueba es una copia temporal con las constantes parcheadas.

```bash
# 1. Descubrir constantes ajustables y sugerir rangos (edita params.json después)
python tune.py discover --bot camalar_v0.7_wards --params params.json

# 2. Cribado: ¿qué constantes importan realmente?
python tune.py screen   --bot camalar_v0.7_wards --opponent camalar_v0.7 --params params.json --workers 4

# 3. Escalada de las más sensibles
python tune.py climb    --bot camalar_v0.7_wards --opponent camalar_v0.7 --params params.json --top 8

# 4. Validación en mapas no usados durante el ajuste
python tune.py validate --bot camalar_v0.7_wards --opponent camalar_v0.7 --params params.json
```

- **Puntuación** (más alta es mejor): `victoria (1/0) + 0.25 · clip(dif_gemas, ±1000)/1000 − penalización_fuel · fuel_agotado`.
- Todo lo evaluado se guarda en caché (`tune_state/state.json`), así que se puede parar y reanudar.
- [`params.json`](params.json) define, por constante, el archivo, valor por defecto, rango, si está activa (`enabled`) y las restricciones entre constantes (p. ej. `WAIT_MIN_RATIO <= START_RATIO`). Las constantes de formato binario (`*_BYTE`, `*_BIT`, `lookup_codec`) están excluidas a propósito porque corromperían la memoria del draft.

### `ver_logs.py` — logs de un replay

Extrae del `.repl26a` (un zip) la salida estándar de cada equipo.

```bash
python ver_logs.py                          # último replay de replays/
python ver_logs.py replays/partida.repl26a  # un replay concreto
python ver_logs.py replays/partida.repl26a "RE-PLAN"   # solo las líneas que contienen el filtro
```

Genera `logs/<replay>_equipo_a.txt` y `logs/<replay>_equipo_b.txt`.

---

## Historial de versiones

| Versión | Notas |
| --- | --- |
| `Sprint_1/camalar_v0.0 … v0.7` | Primer sprint: bot base y mejoras sucesivas (draft, captura coordinada, wards). |
| `camalar_v0.7_wards` | Variante con uso de wards; base de las pruebas de `tune.py`. |
| `camalar_v1.0`, `camalar_v1.1` | Reestructuración modular (roster, hunt, camp_fight, draft con tablas). |
| `camalar_v1.2` | Añade uso de dashes; la mejora resultó marginal (ver último commit). |

---

## Documentación incluida

- [`GameRules.md`](GameRules.md) — reglas del juego, campeones, habilidades, items, visión y fuel.
- [`BotAPIPython.md`](BotAPIPython.md) — referencia de la API de Python para los bots.
- [`sdk/`](sdk) — SDKs oficiales en Python, C++, Rust y OCaml, con plantillas.

---

## Autores

Proyecto desarrollado por el equipo **Camalares** para Cambridge Battlecode Autumn '26.
Desarrollado por: @iAndresGT , @PabloVc-77 y @Davisuco28
