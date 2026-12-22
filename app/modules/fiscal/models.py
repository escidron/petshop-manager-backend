from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config.database import Base


class TenantFiscalConfig(Base):
    __tablename__ = "tenant_fiscal_configs"

    id: Mapped[int] = mapped_column(primary_key=True)

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # Add-on package tracking (valor zero por padrão; pronto para cobrança futura como o módulo WhatsApp)
    addon_package_id: Mapped[str] = mapped_column(
        String(50), default="nfce_starter", server_default="nfce_starter", nullable=False
    )
    addon_status: Mapped[str] = mapped_column(
        String(30), default="inactive", server_default="inactive", nullable=False
    )  # inactive | active
    addon_price_cents: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    addon_activated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Opt-in operacional de emissão
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    environment: Mapped[str] = mapped_column(
        String(20), default="homologacao", server_default="homologacao", nullable=False
    )  # homologacao | producao
    provider_override: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )  # mock | focus_nfe (None herda settings.FISCAL_PROVIDER)

    # Dados cadastrais fiscais do emitente
    cnpj: Mapped[str | None] = mapped_column(String(14), nullable=True)
    razao_social: Mapped[str | None] = mapped_column(String(200), nullable=True)
    nome_fantasia: Mapped[str | None] = mapped_column(String(200), nullable=True)
    inscricao_estadual: Mapped[str | None] = mapped_column(String(30), nullable=True)
    regime_tributario: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )  # 1=Simples Nacional, 2=Simples Excesso, 3=Regime Normal
    codigo_municipio_ibge: Mapped[str | None] = mapped_column(String(7), nullable=True)

    # Credenciais NFC-e (armazenadas criptografadas com Fernet)
    csc_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    csc_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Integração Focus NFe (somente preenchido quando ativado com provider focus_nfe)
    focus_company_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    focus_token_homologacao_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    focus_token_producao_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Metadados do Certificado Digital A1 (nunca persiste .pfx nem senha em texto puro)
    certificate_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    certificate_uploaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    certificate_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Numeração e comportamento no PDV
    nfce_serie: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    nfce_next_number: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    auto_emit_on_sale: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )

    # Padrões tributários de fallback para produtos sem preenchimento específico
    default_cfop: Mapped[str] = mapped_column(
        String(10), default="5102", server_default="5102", nullable=False
    )
    default_csosn: Mapped[str] = mapped_column(
        String(10), default="102", server_default="102", nullable=False
    )
    default_origem: Mapped[str] = mapped_column(
        String(2), default="0", server_default="0", nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    tenant = relationship("Tenant")


class FiscalDocument(Base):
    __tablename__ = "fiscal_documents"
    __table_args__ = (
        Index("ix_fiscal_documents_tenant_created", "tenant_id", "created_at"),
        Index("ix_fiscal_documents_tenant_status", "tenant_id", "status"),
        Index(
            "uq_fiscal_documents_active_sale",
            "sale_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'processing', 'authorized')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sale_id: Mapped[int] = mapped_column(
        ForeignKey("sales.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Chave determinística de idempotência enviada ao provedor
    ref: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    model: Mapped[str] = mapped_column(
        String(5), default="65", server_default="65", nullable=False
    )  # 65 = NFC-e
    environment: Mapped[str] = mapped_column(
        String(20), default="homologacao", server_default="homologacao", nullable=False
    )
    provider: Mapped[str] = mapped_column(
        String(30), default="mock", server_default="mock", nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(30), default="pending", server_default="pending", nullable=False, index=True
    )  # pending | processing | authorized | rejected | cancelled | error

    numero: Mapped[int | None] = mapped_column(Integer, nullable=True)
    serie: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chave_acesso: Mapped[str | None] = mapped_column(String(44), nullable=True, index=True)
    protocolo: Mapped[str | None] = mapped_column(String(50), nullable=True)

    total_products_amount: Mapped[float] = mapped_column(
        Numeric(10, 2), nullable=False, default=0.0
    )
    discount_amount: Mapped[float] = mapped_column(
        Numeric(10, 2), nullable=False, default=0.0
    )
    customer_cpf: Mapped[str | None] = mapped_column(String(14), nullable=True)

    danfe_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    xml_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    qrcode_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_xml_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    sefaz_status_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    sefaz_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    attempt_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    raw_request_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    raw_response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    authorized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    sale = relationship("Sale")
    events = relationship(
        "FiscalEventLog",
        back_populates="document",
        cascade="all, delete-orphan",
        order_by="FiscalEventLog.created_at.desc()",
    )


class FiscalEventLog(Base):
    __tablename__ = "fiscal_event_logs"

    id: Mapped[int] = mapped_column(primary_key=True)

    fiscal_document_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    document = relationship("FiscalDocument", back_populates="events")
