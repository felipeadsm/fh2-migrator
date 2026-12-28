"""Consistent backup of state.db (SQLite backup API, safe with WAL). Does not change the source database.

Writes to <state.db folder>/backups/state-YYYYMMDD-HHMMSS.db (inside data/, which git ignores).
Run it with no fh2mig command active on the same organization. Usage (from the repository root):

  docker run --rm -v "${PWD}:/work" -w /work --entrypoint python fh2mig-dev \
      skills/fh2-migrate/scripts/backup_state.py data/org-a/state/state.db
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src = Path(sys.argv[1])
    if not src.is_file():
        sys.exit(f"state.db not found: {src}")
    dest = src.parent / "backups" / f"state-{time.strftime('%Y%m%d-%H%M%S')}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    d = sqlite3.connect(str(dest))
    try:
        s.backup(d)
        ok = d.execute("PRAGMA integrity_check").fetchone()[0]
        n = d.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    finally:
        d.close()
        s.close()
    print(f"backup: {dest}  items: {n:,}  integrity: {ok}")
    if ok != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main()
