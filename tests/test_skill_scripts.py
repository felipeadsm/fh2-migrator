"""Scripts da skill (backup e estudo do estado), rodados como o agente roda, sobre um estado gerado pela CLI."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/fh2-migrate/scripts"


def _run(name: str, *args: str) -> str:
    r = subprocess.run([sys.executable, str(SCRIPTS / name), *args], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_backup_e_estudo_leem_o_estado_sem_alterar(cli, fh2, env):
    cli("analyze")
    assert "integrity: ok" in _run("backup_state.py", str(env.state_db))
    copy = next((env.state_db.parent / "backups").glob("state-*.db"))
    before = copy.read_bytes()
    out = json.loads(_run("study_state.py", "--db", str(copy), "-p", "area teste"))[0]
    assert out["project"] == "Area Teste" and out["media"]["files"] == 30 and out["media"]["folders"] == 3
    assert out["routes"]["total"] == 3 and out["routes"]["names_with_underscore"] == 1
    assert out["annotations"]["elements"] == 5 and out["annotations"]["types_outside_default_ELEMENT_TYPE_MAP"] == {"5": 1}
    assert out["models"]["total"] >= 2 and out["upload_failures"] == []
    assert copy.read_bytes() == before
