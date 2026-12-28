class FH2Error(Exception):
    """Erro base da ferramenta."""


class ConfigError(FH2Error):
    """Configuração ausente ou inválida."""


class ApiError(FH2Error):
    """Resposta de erro de uma API FH2 (HTTP ou envelope code != 0)."""

    def __init__(self, message: str, *, status: int | None = None, code: object = None,
                 path: str = "", retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.path = path
        self.retryable = retryable


class DownloadError(FH2Error):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class UploadError(FH2Error):
    """Falha ao enviar ao storage ou registrar no OP."""
