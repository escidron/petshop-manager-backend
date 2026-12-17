from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.modules.fiscal.models import TenantFiscalConfig
from app.modules.fiscal.validator import PreparedNfcePayload


@dataclass(frozen=True)
class CompanySyncResult:
    external_company_id: str
    token_homologacao: str | None = None
    token_producao: str | None = None
    raw_response: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EmissionResult:
    status: str  # authorized | processing | rejected
    numero: int | None = None
    serie: int | None = None
    chave_acesso: str | None = None
    protocolo: str | None = None
    danfe_url: str | None = None
    xml_url: str | None = None
    qrcode_url: str | None = None
    sefaz_status_code: str | None = None
    sefaz_message: str | None = None
    authorized_at: datetime | None = None
    raw_request: dict[str, Any] = field(default_factory=dict)
    raw_response: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CancellationResult:
    status: str  # cancelled | rejected
    sefaz_status_code: str | None = None
    sefaz_message: str | None = None
    cancel_xml_url: str | None = None
    cancelled_at: datetime | None = None
    raw_response: dict[str, Any] = field(default_factory=dict)


class FiscalProvider(ABC):
    provider_name: str = "base"

    @abstractmethod
    def sync_company(
        self,
        config: TenantFiscalConfig,
        *,
        csc_token: str | None,
        tenant_address: dict[str, str | None],
    ) -> CompanySyncResult:
        """Cadastra ou atualiza a empresa emitente no provedor fiscal."""

    @abstractmethod
    def upload_certificate(
        self,
        config: TenantFiscalConfig,
        *,
        pfx_bytes: bytes,
        password: str,
    ) -> dict[str, Any]:
        """Envia o certificado digital A1 (.pfx) para o cofre do provedor."""

    @abstractmethod
    def deactivate_company(self, config: TenantFiscalConfig) -> None:
        """Desativa/desvincula a empresa no provedor quando o tenant desativa o módulo."""

    @abstractmethod
    def emit_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        payload: PreparedNfcePayload,
        company_token: str | None,
    ) -> EmissionResult:
        """Emite uma NFC-e (Modelo 65) de forma idempotente usando ref."""

    @abstractmethod
    def query_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> EmissionResult:
        """Consulta o status atual de uma NFC-e por ref (reconciliação/idempotência)."""

    @abstractmethod
    def cancel_nfce(
        self,
        *,
        ref: str,
        reason: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> CancellationResult:
        """Cancela uma NFC-e previamente autorizada."""
