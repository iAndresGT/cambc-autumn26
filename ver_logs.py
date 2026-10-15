import sys
import zipfile
from pathlib import Path

REPLAYS_DIR = Path("replays")
LOGS_DIR = Path("logs")


def latest_replay():
    files = sorted(REPLAYS_DIR.glob("*.repl26a"), key=lambda p: p.stat().st_mtime)
    if not files:
        sys.exit(f"No hay .repl26a en {REPLAYS_DIR}/")
    return files[-1]


def main():
    # Uso: python ver_logs.py [replay.repl26a] [filtro]
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else latest_replay()
    filtro = sys.argv[2] if len(sys.argv) > 2 else None

    LOGS_DIR.mkdir(exist_ok=True)

    with zipfile.ZipFile(path) as z:
        for team, nombre in (("team-a", "equipo_a"), ("team-b", "equipo_b")):
            raw = z.read(f"{team}.stdout")
            # Quitamos los marcadores binarios de la línea de tiempo
            text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
            lines = text.splitlines()
            if filtro:
                lines = [l for l in lines if filtro in l]

            out = LOGS_DIR / f"{path.stem}_{nombre}.txt"
            out.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"{out}  ({len(lines)} líneas)")


main()