import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "lab" / "poc" / "src", Path(__file__).resolve().parent, ROOT / "scripts" / "poc"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
