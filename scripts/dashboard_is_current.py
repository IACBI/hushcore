"""Exit with 0 if the built dashboard is newer than its sources. The launchers build it again otherwise."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

sources = [p for pattern in ("*.js", "*.html", "*.css", "package-lock.json", "public/**/*") for p in FRONTEND.glob(pattern)]
built = (ROOT / "backend" / "static" / "index.html").stat().st_mtime
sys.exit(any(p.stat().st_mtime > built for p in sources))
