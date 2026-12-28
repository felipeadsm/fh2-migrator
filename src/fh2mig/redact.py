"""Remoção de segredos de qualquer texto que possa chegar a log, relatório ou terminal."""
import re

_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_SIGNED_URL = re.compile(r"(https?://[^\s\"'<>?]+)\?[^\s\"'<>]*")
_KV = re.compile(
    r"(?i)(x-user-token|authorization|access_key_secret|security_token|secret_key|password|token)"
    r"(\"?\s*[:=]\s*\"?)(?:Bearer\s+)?[^\s\",}&]+"
)


def scrub(text: object, secrets: tuple[str, ...] = ()) -> str:
    out = str(text)
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "***")
    out = _JWT.sub("***", out)
    out = _SIGNED_URL.sub(r"\1?<assinatura-removida>", out)
    out = _KV.sub(r"\1\2***", out)
    return out


def mask(value: str) -> str:
    """Descreve um segredo sem revelá-lo."""
    return f"<definido, {len(value)} caracteres>" if value else "<vazio>"
