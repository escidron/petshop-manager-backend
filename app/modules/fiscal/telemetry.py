import logging
from typing import Any

import sentry_sdk

from app.modules.fiscal.exceptions import (
    FiscalAuthError,
    FiscalError,
    FiscalProviderUnavailableError,
    FiscalSefazRejectionError,
    FiscalTimeoutError,
    FiscalValidationError,
)

logger = logging.getLogger("app.modules.fiscal")

SENSITIVE_KEYS = {
    "csc",
    "csc_token",
    "csc_token_encrypted",
    "token",
    "token_nfce_homologacao",
    "token_nfce_producao",
    "token_homologacao",
    "token_producao",
    "focus_token_homologacao_encrypted",
    "focus_token_producao_encrypted",
    "password",
    "senha",
    "senha_certificado",
    "arquivo_certificado_base64",
    "certificate_base64",
    "pfx_base64",
    "authorization",
    "x-webhook-secret",
}


def sanitize_fiscal_payload(data: Any) -> Any:
    """Remove ou mascara recursivamente segredos fiscais antes de logar ou enviar ao Sentry."""
    if isinstance(data, dict):
        sanitized: dict[str, Any] = {}
        for key, value in data.items():
            if str(key).lower() in SENSITIVE_KEYS:
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = sanitize_fiscal_payload(value)
        return sanitized
    if isinstance(data, list):
        return [sanitize_fiscal_payload(item) for item in data]
    return data


def add_fiscal_breadcrumb(
    message: str,
    *,
    operation: str,
    provider: str,
    data: dict[str, Any] | None = None,
    level: str = "info",
) -> None:
    sentry_sdk.add_breadcrumb(
        category="fiscal",
        message=message,
        level=level,
        data=sanitize_fiscal_payload(
            {
                "operation": operation,
                "provider": provider,
                **(data or {}),
            }
        ),
    )


def report_fiscal_error(
    exc: Exception,
    *,
    tenant_id: int,
    provider: str,
    environment: str,
    operation: str,
    sale_id: int | None = None,
    document_id: int | None = None,
    ref: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """
    Reporta falhas fiscais ao Sentry seguindo política anti-ruído:
    - FiscalValidationError: apenas log local (erro de cadastro/entrada do usuário).
    - FiscalSefazRejectionError: Sentry warning (agrupado por cStat).
    - FiscalTimeoutError / FiscalProviderUnavailableError / FiscalAuthError / Exception inesperada:
      Sentry error com fingerprint agrupado e contexto sanitizado.
    """
    safe_extra = sanitize_fiscal_payload(
        {
            "tenant_id": tenant_id,
            "sale_id": sale_id,
            "fiscal_document_id": document_id,
            "ref": ref,
            **(extra or {}),
        }
    )

    if isinstance(exc, FiscalValidationError):
        logger.info(
            "[fiscal:%s] Validation error tenant=%s sale=%s code=%s msg=%s",
            operation,
            tenant_id,
            sale_id,
            exc.error_code,
            exc.message,
        )
        return

    if isinstance(exc, FiscalSefazRejectionError):
        logger.warning(
            "[fiscal:%s] SEFAZ rejection tenant=%s sale=%s ref=%s cStat=%s msg=%s",
            operation,
            tenant_id,
            sale_id,
            ref,
            exc.sefaz_status_code,
            exc.message,
        )
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("module", "fiscal")
            scope.set_tag("fiscal_provider", provider)
            scope.set_tag("fiscal_environment", environment)
            scope.set_tag("fiscal_operation", operation)
            scope.set_tag("tenant_id", str(tenant_id))
            if exc.sefaz_status_code:
                scope.set_tag("sefaz_status_code", str(exc.sefaz_status_code))
            scope.fingerprint = [
                "fiscal-sefaz-rejection",
                provider,
                operation,
                str(exc.sefaz_status_code or exc.error_code),
            ]
            scope.set_context("fiscal", safe_extra)
            sentry_sdk.capture_message(
                f"Rejeição SEFAZ ({exc.sefaz_status_code or exc.error_code}) em {operation}: {exc.message}",
                level="warning",
            )
        return

    error_code = exc.error_code if isinstance(exc, FiscalError) else type(exc).__name__
    logger.error(
        "[fiscal:%s] Provider/System error tenant=%s sale=%s ref=%s code=%s err=%s",
        operation,
        tenant_id,
        sale_id,
        ref,
        error_code,
        str(exc),
    )
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("module", "fiscal")
        scope.set_tag("fiscal_provider", provider)
        scope.set_tag("fiscal_environment", environment)
        scope.set_tag("fiscal_operation", operation)
        scope.set_tag("tenant_id", str(tenant_id))
        scope.set_tag("fiscal_error_code", error_code)
        if isinstance(exc, FiscalAuthError):
            scope.set_tag("alert_type", "fiscal_auth")
        elif isinstance(exc, (FiscalTimeoutError, FiscalProviderUnavailableError)):
            scope.set_tag("alert_type", "fiscal_availability")
        scope.fingerprint = ["fiscal-error", provider, operation, error_code]
        scope.set_context("fiscal", safe_extra)
        sentry_sdk.capture_exception(exc)
