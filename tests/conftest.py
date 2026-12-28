from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from e2e.fake_fh2 import CLOUD_TOKEN, OP_ORG, OP_TOKEN, FakeFH2, Server
from fh2mig.cli import app
from fh2mig.phases import upload as upmod


@dataclass
class Env:
    root: Path
    envfile: Path
    data: Path
    state_db: Path
    download_dir: Path
    report_dir: Path
    outputs: list


@pytest.fixture
def fh2():
    fake = FakeFH2()
    srv = Server(fake).start()
    yield fake, srv
    srv.stop()


@pytest.fixture
def env(fh2, tmp_path, monkeypatch):
    _, srv = fh2
    e = Env(root=tmp_path, envfile=tmp_path / "e2e.env", data=tmp_path / "data", state_db=tmp_path / "data/state/state.db",
            download_dir=tmp_path / "data/downloads", report_dir=tmp_path / "data/reports", outputs=[])
    e.envfile.write_text("")  # .env vazio explícito: o teste nunca lê o .env real do desenvolvedor
    for k, v in {
        "CLOUD_HOST": srv.base, "CLOUD_USER_TOKEN": CLOUD_TOKEN, "ONPREM_HOST": srv.base, "ONPREM_USER_TOKEN": OP_TOKEN,
        "ONPREM_ORG_UUID": OP_ORG, "DOWNLOAD_DIR": str(e.download_dir), "STATE_DB": str(e.state_db),
        "REPORT_DIR": str(e.report_dir), "CONCURRENCY": "4", "HTTP_RETRIES": "1", "HTTP_BACKOFF_S": "0",
        "TASKS_SINCE": (date.today() - timedelta(days=20)).isoformat(), "UPLOAD_MBPS": "800",
        "PROJECTS": "", "CREATE_MISSING_PROJECTS": "true",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(upmod, "WAYLINE_POLL_S", 0.01)
    return e


@pytest.fixture
def cli(env):
    """Invoca a CLI de verdade (typer) — mesmo código que o usuário roda."""
    def run(command: str, *args: str, input: str | None = None, ok: bool = True):
        r = CliRunner().invoke(app, [command, "--env-file", str(env.envfile), *args], input=input)
        env.outputs.append(r.output)
        if ok and r.exit_code != 0:
            raise AssertionError(f"`{command}` saiu com {r.exit_code}\n{r.output}\n{r.exception!r}")
        return r
    return run
