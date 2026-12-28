"""Credenciais STS do projeto e upload S3-compatível (OSS/S3/MinIO) — contrato do OP em
docs: POST /storage/api/v1/workspaces/{ws}/sts."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path

from .errors import UploadError


@dataclass
class Sts:
    provider: str
    region: str
    endpoint: str
    bucket: str
    prefix: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    token: str = field(repr=False)
    expires_at: float = 0.0  # monotonic


def parse_sts(data: dict | None) -> Sts:
    if not isinstance(data, dict):
        raise UploadError("resposta STS vazia")
    cred = data.get("credentials") or {}
    missing = [k for k, v in (("endpoint", data.get("endpoint")), ("bucket", data.get("bucket")),
                              ("object_key_prefix", data.get("object_key_prefix")),
                              ("credentials.access_key_id", cred.get("access_key_id")),
                              ("credentials.access_key_secret", cred.get("access_key_secret"))) if not v]
    if missing:
        raise UploadError(f"STS sem campos: {', '.join(missing)}")
    endpoint = str(data["endpoint"])
    if not endpoint.startswith(("http://", "https://")):
        endpoint = "https://" + endpoint
    return Sts(provider=str(data.get("provider") or "s3").lower(), region=str(data.get("region") or "us-east-1"),
               endpoint=endpoint, bucket=data["bucket"], prefix=str(data["object_key_prefix"]).strip("/"),
               access_key=cred["access_key_id"], secret_key=cred["access_key_secret"],
               token=cred.get("security_token") or "",
               expires_at=time.monotonic() + float(cred.get("expire") or 900))  # 'expire' = segundos restantes


def object_key(sts: Sts, *parts: str) -> str:
    clean = "/".join(p.strip("/").replace("\\", "/") for p in parts if p)
    return f"{sts.prefix}/{clean}"


def upload_file(sts: Sts, local: Path, key: str) -> None:
    """Síncrono (rodar em thread). Multipart automático para arquivos grandes."""
    import boto3
    from boto3.s3.transfer import TransferConfig
    from botocore.config import Config

    s3 = boto3.client(
        "s3", endpoint_url=sts.endpoint, region_name=sts.region, aws_access_key_id=sts.access_key,
        aws_secret_access_key=sts.secret_key, aws_session_token=sts.token or None,
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"},
                      # MinIO/OSS antigos não aceitam o checksum trailer padrão do boto3 recente
                      request_checksum_calculation="when_required", response_checksum_validation="when_required",
                      s3={"addressing_style": "path" if sts.provider == "minio" else "auto"}),
    )
    s3.upload_file(str(local), sts.bucket, key,
                   Config=TransferConfig(multipart_threshold=64 * 1024 * 1024, multipart_chunksize=32 * 1024 * 1024,
                                         max_concurrency=4))


class StsCache:
    """Reaproveita o STS por projeto até faltar ~2 min para expirar."""

    def __init__(self, fetch):
        self._fetch = fetch
        self._cache: dict[str, Sts] = {}
        self._lock = asyncio.Lock()

    async def get(self, workspace: str) -> Sts:
        async with self._lock:
            s = self._cache.get(workspace)
            if s is None or s.expires_at - time.monotonic() < 120:
                s = parse_sts(await self._fetch(workspace))
                self._cache[workspace] = s
            return s
