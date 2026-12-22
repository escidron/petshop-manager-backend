from typing import Any


class FiscalError(Exception):
    """Base exception for fiscal module errors."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "FISCAL_ERROR",
        http_status: int = 400,
        sefaz_status_code: str | None = None,
        sefaz_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.http_status = http_status
        self.sefaz_status_code = sefaz_status_code
        self.sefaz_message = sefaz_message
        self.details = details or {}


class FiscalValidationError(FiscalError):
    """User/data/config pre-validation error. Never reported as error in Sentry."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "FISCAL_VALIDATION_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=422,
            details=details,
        )


class FiscalNotFoundError(FiscalError):
    def __init__(self, message: str = "Documento fiscal não encontrado.") -> None:
        super().__init__(message, error_code="FISCAL_NOT_FOUND", http_status=404)


class FiscalConflictError(FiscalError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = "FISCAL_CONFLICT",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=409,
            details=details,
        )


class FiscalSefazRejectionError(FiscalError):
    """Business rejection returned by SEFAZ (e.g. invalid NCM, duplicate, IE error)."""

    def __init__(
        self,
        message: str,
        *,
        sefaz_status_code: str | None = None,
        sefaz_message: str | None = None,
        error_code: str = "SEFAZ_REJECTION",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=422,
            sefaz_status_code=sefaz_status_code,
            sefaz_message=sefaz_message,
            details=details,
        )


class FiscalTimeoutError(FiscalError):
    """Network or SEFAZ timeout when communicating with fiscal provider."""

    def __init__(
        self,
        message: str = "Tempo limite excedido ao comunicar com o servidor fiscal. O documento ficará pendente para reenvio.",
        *,
        error_code: str = "FISCAL_PROVIDER_TIMEOUT",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=504,
            details=details,
        )


class FiscalProviderUnavailableError(FiscalError):
    """Provider 5xx or transient infrastructure error."""

    def __init__(
        self,
        message: str = "Serviço fiscal temporariamente indisponível. A venda foi salva e o cupom pode ser reenviado.",
        *,
        error_code: str = "FISCAL_PROVIDER_UNAVAILABLE",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=503,
            details=details,
        )


class FiscalAuthError(FiscalError):
    """Authentication/authorization failure with fiscal provider or invalid/expired certificate."""

    def __init__(
        self,
        message: str = "Falha de autenticação com o provedor fiscal ou certificado digital inválido.",
        *,
        error_code: str = "FISCAL_AUTH_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=502,
            details=details,
        )
