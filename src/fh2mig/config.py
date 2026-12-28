from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values, find_dotenv

from .errors import ConfigError
from .redact import mask


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "sim", "on"}


def _host(v: str) -> str:
    """Normaliza para o host raiz: sem barra final nem /openapi/vX."""
    v = (v or "").strip().rstrip("/")
    return re.sub(r"/openapi/v[\d.]+$", "", v)


def _parse_type_map(raw: str) -> tuple[tuple[int, int], ...]:
    """'1=3;7=4' acrescenta/substitui pares tipo-Cloud=tipo-OP sobre o padrão (0=0;1=1;2=2;7=7: ponto, linha, polígono, círculo, medido no OP)."""
    base = {0: 0, 1: 1, 2: 2, 7: 7}
    for part in raw.split(";"):
        if not part.strip():
            continue
        try:
            a, b = part.split("=", 1)
            base[int(a)] = int(b)
        except ValueError:
            raise ConfigError(f"ELEMENT_TYPE_MAP inválido perto de {part.strip()!r}: use '1=3;7=4' (tipo na Cloud=tipo no OP)")
    return tuple(sorted(base.items()))


def _parse_map(raw: str) -> tuple[tuple[str, str], ...]:
    """'Projeto A=PROJETO A;Projeto B=Outro nome' -> pares (cloud, onprem)."""
    out = []
    for part in raw.split(";"):
        if not part.strip():
            continue
        if "=" not in part:
            raise ConfigError(f"PROJECT_MAP inválido perto de {part.strip()!r}: use 'nome na Cloud=nome no OP;...'")
        a, b = part.split("=", 1)
        out.append((a.strip(), b.strip()))
    return tuple(out)


def jwt_claim(token: str, claim: str) -> str:
    parts = token.strip().split(".")
    if len(parts) != 3:
        return ""
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return str(data.get(claim) or "")
    except Exception:
        return ""


@dataclass(frozen=True)
class Settings:
    cloud_host: str = ""
    cloud_token: str = field(default="", repr=False)
    cloud_verify_tls: bool = True
    onprem_host: str = ""
    onprem_token: str = field(default="", repr=False)
    onprem_auth_mode: str = "both"
    onprem_org_uuid: str = ""
    onprem_verify_tls: bool = True
    create_missing_projects: bool = True
    download_dir: Path = Path("./data/downloads")
    state_db: Path = Path("./data/state/state.db")
    report_dir: Path = Path("./data/reports")
    concurrency: int = 6
    upload_mbps: float | None = None
    tasks_since: str = "2025-01-01"
    http_retries: int = 4
    http_backoff_s: float = 1.0
    projects: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()  # pastas da mídia fora da migração (ver exclude.py)
    project_map: tuple[tuple[str, str], ...] = ()  # (nome na Cloud, nome/uuid no OP)
    # tipo de elemento de mapa na Cloud -> tipo no OP. Só 0 (ponto) e 2 (polígono) têm equivalente documentado.
    element_type_map: tuple[tuple[int, int], ...] = ((0, 0), (1, 1), (2, 2), (7, 7))

    def __repr__(self) -> str:  # nunca expõe tokens
        return (
            f"Settings(cloud_host={self.cloud_host!r}, cloud_token={mask(self.cloud_token)}, "
            f"onprem_host={self.onprem_host!r}, onprem_token={mask(self.onprem_token)}, "
            f"concurrency={self.concurrency})"
        )

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.cloud_token, self.onprem_token) if s)

    @classmethod
    def load(cls, env_file: "str | list[str] | None" = None) -> "Settings":
        """Camadas: arquivos na ordem dada (o último não-vazio vence); o ambiente real vence todos.
        Permite um .env.onprem compartilhado + um .env por organização da Cloud."""
        files = [env_file] if isinstance(env_file, str) else list(env_file or [])
        merged: dict[str, str] = {}
        if not files and find_dotenv(usecwd=True):
            files = [find_dotenv(usecwd=True)]
        for f in files:
            if not Path(f).is_file():
                raise ConfigError(f"arquivo de configuração não encontrado: {f}")
            merged.update({k: v for k, v in dotenv_values(f).items() if v not in (None, "")})
        e = {**merged, **{k: v for k, v in os.environ.items() if v != ""}}
        mbps = (e.get("UPLOAD_MBPS") or "").strip()
        try:
            conc = max(1, min(32, int(e.get("CONCURRENCY") or 6)))
        except ValueError as exc:
            raise ConfigError("CONCURRENCY deve ser um inteiro") from exc
        mode = (e.get("ONPREM_AUTH_MODE") or "both").strip().lower()
        if mode not in {"x-user-token", "bearer", "both"}:
            raise ConfigError("ONPREM_AUTH_MODE deve ser x-user-token, bearer ou both")
        return cls(
            cloud_host=_host(e.get("CLOUD_HOST", "")),
            cloud_token=(e.get("CLOUD_USER_TOKEN") or "").strip(),
            cloud_verify_tls=_bool(e.get("CLOUD_VERIFY_TLS"), True),
            onprem_host=_host(e.get("ONPREM_HOST", "")),
            onprem_token=(e.get("ONPREM_USER_TOKEN") or "").strip(),
            onprem_auth_mode=mode,
            onprem_org_uuid=(e.get("ONPREM_ORG_UUID") or "").strip(),
            onprem_verify_tls=_bool(e.get("ONPREM_VERIFY_TLS"), True),
            create_missing_projects=_bool(e.get("CREATE_MISSING_PROJECTS"), True),
            download_dir=Path(e.get("DOWNLOAD_DIR") or "./data/downloads"),
            state_db=Path(e.get("STATE_DB") or "./data/state/state.db"),
            report_dir=Path(e.get("REPORT_DIR") or "./data/reports"),
            concurrency=conc,
            upload_mbps=float(mbps) if mbps else None,
            http_retries=max(0, int(e.get("HTTP_RETRIES") or 4)),
            http_backoff_s=max(0.0, float(e.get("HTTP_BACKOFF_S") or 1.0)),
            tasks_since=(e.get("TASKS_SINCE") or "2025-01-01").strip(),
            projects=tuple(p.strip() for p in (e.get("PROJECTS") or "").split(",") if p.strip()),
            exclude=tuple(x.strip() for x in (e.get("EXCLUDE") or "").split(";") if x.strip()),
            project_map=_parse_map(e.get("PROJECT_MAP") or ""),
            element_type_map=_parse_type_map(e.get("ELEMENT_TYPE_MAP") or ""),
        )

    def require_cloud(self) -> None:
        if not self.cloud_host or not self.cloud_token:
            raise ConfigError("Defina CLOUD_HOST e CLOUD_USER_TOKEN no .env (veja .env.example).")

    def require_onprem(self) -> None:
        if not self.onprem_host or not self.onprem_token:
            raise ConfigError("Defina ONPREM_HOST e ONPREM_USER_TOKEN no .env (veja .env.example).")

    def dest_name_for(self, cloud_project_name: str) -> str:
        """Nome (ou uuid) do projeto de destino no OP para um projeto da Cloud."""
        from .names import norm

        for src, dst in self.project_map:
            if norm(src) == norm(cloud_project_name):
                return dst
        return cloud_project_name

    @property
    def org_uuid(self) -> str:
        return self.onprem_org_uuid or jwt_claim(self.onprem_token, "organization_uuid")
