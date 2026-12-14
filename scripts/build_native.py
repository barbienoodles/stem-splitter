"""Compila la libreria nativa bs_stretch e la copia in stem_splitter/_native/."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build" / "native"
DEST = ROOT / "stem_splitter" / "_native"
NAMES = ("libbs_stretch.so", "libbs_stretch.dylib", "bs_stretch.dll")


def main() -> int:
    subprocess.run(
        ["cmake", "-S", str(ROOT / "native"), "-B", str(BUILD), "-DCMAKE_BUILD_TYPE=Release"],
        check=True,
    )
    subprocess.run(["cmake", "--build", str(BUILD), "--config", "Release"], check=True)
    DEST.mkdir(parents=True, exist_ok=True)
    found = [p for n in NAMES for p in BUILD.rglob(n)]
    if not found:
        print("Libreria non trovata dopo la compilazione", file=sys.stderr)
        return 1
    for p in found:
        shutil.copy2(p, DEST / p.name)
        print(f"copiata {p.name} in {DEST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
