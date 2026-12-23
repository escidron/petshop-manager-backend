from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.utils.timezone import to_brazil_datetime


class FiscalAddonPackageInfo(BaseModel):
    id: str
    name: str
    description: str
    price_cents: int
    period: str = "/mês"
    is_free_tier: bool = True
    features: list[str] = []


class FiscalAddonStatusResponse(BaseModel):
    addon_package_id: str
    addon_status: Literal["inactive", "active"]
    addon_price_cents: int
    addon_activated_at: datetime | None = None
    package: FiscalAddonPackageInfo

    @field_serializer("addon_activated_at")
    def serialize_addon_activated_at(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)


class FiscalAddonActivateRequest(BaseModel):
    package_id: str = "nfce_starter"


class TenantFiscalConfigUpdate(BaseModel):
    is_enabled: bool | None = None
    environment: Literal["homologacao", "producao"] | None = None
    provider_override: Literal["mock", "focus_nfe"] | None = None
    cnpj: str | None = Field(default=None, max_length=20)
    razao_social: str | None = Field(default=None, max_length=200)
    nome_fantasia: str | None = Field(default=None, max_length=200)
    inscricao_estadual: str | None = Field(default=None, max_length=30)
    regime_tributario: Literal[1, 2, 3] | None = None
    codigo_municipio_ibge: str | None = Field(default=None, max_length=10)
    csc_id: str | None = Field(default=None, max_length=20)
    csc_token: str | None = Field(default=None, max_length=200)
    focus_token_homologacao: str | None = Field(default=None, max_length=200)
    nfce_serie: int | None = Field(default=None, ge=1, le=999)
    nfce_next_number: int | None = Field(default=None, ge=1)
    auto_emit_on_sale: bool | None = None
    default_cfop: str | None = Field(default=None, max_length=10)
    default_csosn: str | None = Field(default=None, max_length=10)
    default_origem: str | None = Field(default=None, max_length=2)
    # Endereço da loja (sincronizado diretamente com o cadastro do Tenant)
    cep: str | None = Field(default=None, max_length=15)
    street: str | None = Field(default=None, max_length=150)
    number: str | None = Field(default=None, max_length=20)
    complement: str | None = Field(default=None, max_length=100)
    neighborhood: str | None = Field(default=None, max_length=100)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=2)
    # Quando True, sincroniza imediatamente a empresa no provedor fiscal
    sync_now: bool = False


class TenantFiscalConfigResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tenant_id: int
    addon_package_id: str
    addon_status: str
    addon_price_cents: int
    addon_activated_at: datetime | None = None

    is_enabled: bool
    environment: str
    effective_provider: str
    provider_override: str | None = None

    cnpj: str | None = None
    razao_social: str | None = None
    nome_fantasia: str | None = None
    inscricao_estadual: str | None = None
    regime_tributario: int
    codigo_municipio_ibge: str | None = None

    cep: str | None = None
    street: str | None = None
    number: str | None = None
    complement: str | None = None
    neighborhood: str | None = None
    city: str | None = None
    state: str | None = None

    csc_id: str | None = None
    csc_token_masked: str | None = None
    has_csc_token: bool = False

    has_certificate: bool = False
    certificate_subject: str | None = None
    certificate_uploaded_at: datetime | None = None
    certificate_expires_at: datetime | None = None
    certificate_days_remaining: int | None = None

    focus_company_synced: bool = False
    has_focus_token_homologacao: bool = False
    focus_token_homologacao_masked: str | None = None

    nfce_serie: int
    nfce_next_number: int
    auto_emit_on_sale: bool
    default_cfop: str
    default_csosn: str
    default_origem: str

    is_ready_to_emit: bool = False
    missing_requirements: list[str] = []

    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_serializer(
        "addon_activated_at",
        "certificate_uploaded_at",
        "certificate_expires_at",
        "created_at",
        "updated_at",
    )
    def serialize_datetimes(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)


class FiscalCertificateUploadResponse(BaseModel):
    certificate_subject: str
    certificate_uploaded_at: datetime
    certificate_expires_at: datetime
    certificate_days_remaining: int
    synced_with_provider: bool

    @field_serializer("certificate_uploaded_at", "certificate_expires_at")
    def serialize_cert_dates(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)


class FiscalEmitRequest(BaseModel):
    customer_cpf: str | None = Field(default=None, max_length=20)


class FiscalCancelRequest(BaseModel):
    reason: str = Field(..., min_length=15, max_length=255)


class FiscalEventLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    fiscal_document_id: int
    event_type: str
    details: dict[str, Any] | None = None
    created_at: datetime

    @field_serializer("created_at")
    def serialize_created_at(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)


class FiscalDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    sale_id: int
    ref: str
    model: str
    environment: str
    provider: str
    status: str

    numero: int | None = None
    serie: int | None = None
    chave_acesso: str | None = None
    protocolo: str | None = None

    total_products_amount: float
    discount_amount: float
    customer_cpf: str | None = None

    danfe_url: str | None = None
    xml_url: str | None = None
    qrcode_url: str | None = None
    cancel_xml_url: str | None = None

    sefaz_status_code: str | None = None
    sefaz_message: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    attempt_count: int
    next_retry_at: datetime | None = None
    authorized_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    created_at: datetime
    updated_at: datetime

    can_cancel: bool = False
    can_retry: bool = False

    @field_serializer(
        "next_retry_at",
        "authorized_at",
        "cancelled_at",
        "created_at",
        "updated_at",
    )
    def serialize_dates(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)


class FiscalDocumentDetailResponse(FiscalDocumentResponse):
    events: list[FiscalEventLogResponse] = []


class FiscalDocumentListResponse(BaseModel):
    items: list[FiscalDocumentResponse]
    total: int
    start_date: date | None = None
    end_date: date | None = None


class FiscalReconcileSummaryResponse(BaseModel):
    checked: int
    authorized: int
    rejected: int
    still_pending: int
    errors: int
