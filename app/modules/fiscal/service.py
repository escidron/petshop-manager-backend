from datetime import datetime, timedelta, timezone
import hmac
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config.settings import settings
from app.modules.fiscal.crypto import (
    decrypt_secret,
    encrypt_secret,
    inspect_pfx_certificate,
    mask_secret,
)
from app.modules.fiscal.exceptions import (
    FiscalAuthError,
    FiscalConflictError,
    FiscalNotFoundError,
    FiscalProviderUnavailableError,
    FiscalSefazRejectionError,
    FiscalTimeoutError,
    FiscalValidationError,
)
from app.modules.fiscal.models import FiscalDocument, TenantFiscalConfig
from app.modules.fiscal.providers import (
    EmissionResult,
    FiscalProvider,
    FocusNFeProvider,
    MockFiscalProvider,
)
from app.modules.fiscal.repository import FiscalRepository
from app.modules.fiscal.schemas import (
    FiscalAddonPackageInfo,
    FiscalAddonStatusResponse,
    FiscalCertificateUploadResponse,
    FiscalDocumentDetailResponse,
    FiscalDocumentResponse,
    FiscalReconcileSummaryResponse,
    TenantFiscalConfigResponse,
    TenantFiscalConfigUpdate,
)
from app.modules.fiscal.telemetry import (
    add_fiscal_breadcrumb,
    report_fiscal_error,
    sanitize_fiscal_payload,
)
from app.modules.fiscal.validator import (
    is_valid_cnpj,
    only_digits,
    prepare_nfce_payload,
    translate_sefaz_message,
    validate_tenant_fiscal_ready,
)

# CatÃ¡logo de pacotes do mÃ³dulo Fiscal (atualmente R$ 0,00 / incluso; alterar price_cents para monetizar no futuro)
FISCAL_ADDON_CATALOG: dict[str, FiscalAddonPackageInfo] = {
    "nfce_starter": FiscalAddonPackageInfo(
        id="nfce_starter",
        name="Cupom Fiscal (NFC-e)",
        description="EmissÃ£o oficial de NFC-e (Modelo 65) integrada ao PDV para vendas de produtos, com impressÃ£o tÃ©rmica 80mm e cancelamento.",
        price_cents=0,
        period="/mÃªs",
        is_free_tier=True,
        features=[
            "EmissÃ£o oficial de NFC-e (Modelo 65) para produtos",
            "CPF na nota opcional direto no PDV",
            "Rateio automÃ¡tico em vendas mistas (serviÃ§os + produtos)",
            "ImpressÃ£o de DANFE tÃ©rmico 80mm com QR Code",
            "Cancelamento e reenvio em caso de instabilidade da SEFAZ",
        ],
    ),
}

CANCEL_WINDOW_MINUTES = 30
RETRY_BACKOFF_MINUTES = [1, 5, 15, 30, 60]
MAX_AUTO_RETRIES = 5


class FiscalService:
    def __init__(self, provider: FiscalProvider | None = None) -> None:
        self.repository = FiscalRepository()
        self._provider_override = provider

    def resolve_provider(self, config: TenantFiscalConfig | None = None) -> FiscalProvider:
        if self._provider_override is not None:
            return self._provider_override
        name = (
            (config.provider_override if config and config.provider_override else None)
            or settings.FISCAL_PROVIDER
            or "mock"
        ).lower()
        if name == "focus_nfe":
            return FocusNFeProvider()
        return MockFiscalProvider()

    # â”€â”€â”€ Add-on Package (valor zero por padrÃ£o, igual modelo WhatsApp) â”€â”€â”€â”€â”€â”€â”€â”€

    def get_addon_catalog(self) -> list[FiscalAddonPackageInfo]:
        return list(FISCAL_ADDON_CATALOG.values())

    def get_addon_status(self, db: Session, tenant_id: int) -> FiscalAddonStatusResponse:
        config = self.repository.get_config(db, tenant_id)
        pkg_id = config.addon_package_id if config else "nfce_starter"
        pkg = FISCAL_ADDON_CATALOG.get(pkg_id, FISCAL_ADDON_CATALOG["nfce_starter"])
        return FiscalAddonStatusResponse(
            addon_package_id=pkg.id,
            addon_status=config.addon_status if config else "inactive",
            addon_price_cents=config.addon_price_cents if config else pkg.price_cents,
            addon_activated_at=config.addon_activated_at if config else None,
            package=pkg,
        )

    def activate_addon(
        self,
        db: Session,
        tenant_id: int,
        package_id: str = "nfce_starter",
    ) -> FiscalAddonStatusResponse:
        pkg = FISCAL_ADDON_CATALOG.get(package_id)
        if not pkg:
            raise FiscalValidationError(
                f"Pacote fiscal '{package_id}' nÃ£o encontrado.",
                error_code="INVALID_FISCAL_PACKAGE",
            )

        config = self.repository.get_or_create_config(db, tenant_id)
        config.addon_package_id = pkg.id
        config.addon_status = "active"
        config.addon_price_cents = pkg.price_cents
        config.addon_activated_at = datetime.now(timezone.utc)

        tenant = self.repository.get_tenant(db, tenant_id)
        if tenant:
            flags = dict(tenant.feature_flags or {})
            flags["fiscal_nfce"] = True
            tenant.feature_flags = flags
            flag_modified(tenant, "feature_flags")

        db.commit()
        db.refresh(config)
        return self.get_addon_status(db, tenant_id)

    def deactivate_addon(self, db: Session, tenant_id: int) -> FiscalAddonStatusResponse:
        config = self.repository.get_config(db, tenant_id)
        if config:
            provider = self.resolve_provider(config)
            if config.focus_company_id and provider.provider_name == "focus_nfe":
                try:
                    provider.deactivate_company(config)
                except Exception as exc:
                    report_fiscal_error(
                        exc,
                        tenant_id=tenant_id,
                        provider=provider.provider_name,
                        environment=config.environment,
                        operation="deactivate_company",
                    )
            config.addon_status = "inactive"
            config.is_enabled = False
            config.auto_emit_on_sale = False

        tenant = self.repository.get_tenant(db, tenant_id)
        if tenant:
            flags = dict(tenant.feature_flags or {})
            flags["fiscal_nfce"] = False
            tenant.feature_flags = flags
            flag_modified(tenant, "feature_flags")

        db.commit()
        return self.get_addon_status(db, tenant_id)

    # â”€â”€â”€ ConfiguraÃ§Ã£o Fiscal do Tenant â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def get_config(self, db: Session, tenant_id: int) -> TenantFiscalConfigResponse:
        config = self.repository.get_or_create_config(db, tenant_id)
        tenant = self.repository.get_tenant(db, tenant_id)
        db.commit()
        db.refresh(config)
        return self._serialize_config(config, tenant=tenant)

    def setup_and_sync_config(
        self,
        db: Session,
        tenant_id: int,
        data: TenantFiscalConfigUpdate,
        *,
        pfx_bytes: bytes | None = None,
        cert_password: str | None = None,
    ) -> TenantFiscalConfigResponse:
        """
        Fluxo atômico de configuração e sincronização do Cupom Fiscal (NFC-e):
        1. Valida TODOS os campos obrigatórios (CNPJ, Razão Social, IE, Endereço, CSC e Certificado A1)
           ANTES de qualquer chamada externa ao provedor fiscal;
        2. Valida senha e validade do arquivo .pfx localmente antes de criar/atualizar na Focus NFe;
        3. Sincroniza empresa, envia o certificado (quando fornecido) e ativa automaticamente
           a emissão no PDV (is_enabled=True).
        """
        config = self.repository.get_or_create_config(db, tenant_id)
        tenant = self.repository.get_tenant(db, tenant_id)

        if config.addon_status != "active":
            raise FiscalValidationError(
                "Ative o módulo Cupom Fiscal (NFC-e) antes de sincronizar os dados.",
                error_code="FISCAL_ADDON_INACTIVE",
            )

        provider = self.resolve_provider(config)
        is_mock = provider.provider_name == "mock"

        # ─── 1. Validação estrita de todos os campos obrigatórios ANTES de chamar a Focus NFe ───
        clean_cnpj = only_digits(data.cnpj if data.cnpj is not None else config.cnpj)[:14]
        if len(clean_cnpj) != 14 or (not is_mock and not is_valid_cnpj(clean_cnpj)):
            raise FiscalValidationError(
                "Informe um CNPJ válido (14 dígitos) antes de sincronizar.",
                error_code="INVALID_TENANT_CNPJ",
            )

        clean_razao = (data.razao_social if data.razao_social is not None else (config.razao_social or "")).strip()
        if not clean_razao:
            raise FiscalValidationError(
                "Informe a Razão Social da empresa antes de sincronizar.",
                error_code="MISSING_RAZAO_SOCIAL",
            )

        clean_ie = only_digits(
            data.inscricao_estadual if data.inscricao_estadual is not None else config.inscricao_estadual
        )[:30]
        if not clean_ie:
            raise FiscalValidationError(
                "Informe a Inscrição Estadual (IE) — ela é obrigatória pela SEFAZ para emitir NFC-e.",
                error_code="MISSING_IE",
            )

        # Endereço completo (prioriza o enviado; faz fallback para o endereço atual do Tenant)
        eff_cep = only_digits(data.cep if data.cep is not None else (tenant.cep if tenant else None))[:8]
        eff_street = (data.street if data.street is not None else (tenant.street if tenant else None) or "").strip()
        eff_number = (data.number if data.number is not None else (tenant.number if tenant else None) or "").strip()
        eff_complement = (
            data.complement if data.complement is not None else (tenant.complement if tenant else None) or ""
        ).strip()
        eff_neighborhood = (
            data.neighborhood if data.neighborhood is not None else (tenant.neighborhood if tenant else None) or ""
        ).strip()
        eff_city = (data.city if data.city is not None else (tenant.city if tenant else None) or "").strip()
        eff_state = (data.state if data.state is not None else (tenant.state if tenant else None) or "").strip().upper()[:2]

        if len(eff_cep) != 8 or not eff_street or not eff_number or not eff_neighborhood or not eff_city or len(eff_state) != 2:
            raise FiscalValidationError(
                "Preencha o endereço completo da loja (CEP, rua, número, bairro, cidade e UF) antes de sincronizar.",
                error_code="MISSING_TENANT_ADDRESS",
            )

        # CSC (ID + Token novo ou já salvo)
        eff_csc_id = (data.csc_id if data.csc_id is not None else (config.csc_id or "")).strip()
        raw_csc_token = (data.csc_token or "").strip()
        existing_csc_token = decrypt_secret(config.csc_token_encrypted)
        eff_csc_token = raw_csc_token or existing_csc_token or ""

        if not is_mock and (not eff_csc_id or not eff_csc_token):
            raise FiscalValidationError(
                "Informe o ID do CSC e o Código CSC fornecidos pelo contador/SEFAZ antes de sincronizar.",
                error_code="MISSING_CSC",
            )

        # Certificado Digital A1 (.pfx) — valida senha e expiração LOCALMENTE antes de tocar na Focus NFe
        cert_meta = None
        if pfx_bytes:
            if not (cert_password or "").strip():
                raise FiscalValidationError(
                    "Informe a senha do Certificado Digital A1 (.pfx).",
                    error_code="MISSING_CERTIFICATE_PASSWORD",
                )
            cert_meta = inspect_pfx_certificate(pfx_bytes, cert_password.strip())
            if cert_meta.is_expired:
                raise FiscalValidationError(
                    f"O certificado digital enviado venceu em {cert_meta.expires_at.strftime('%d/%m/%Y')}. Utilize um certificado A1 válido.",
                    error_code="CERTIFICATE_EXPIRED",
                )
        elif not is_mock:
            if not config.certificate_uploaded_at:
                raise FiscalValidationError(
                    "Selecione o arquivo do Certificado Digital A1 (.pfx) e digite a senha antes de sincronizar.",
                    error_code="MISSING_CERTIFICATE",
                )
            if config.certificate_expires_at:
                exp = config.certificate_expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= datetime.now(timezone.utc):
                    raise FiscalValidationError(
                        "Seu Certificado Digital A1 está vencido. Envie um certificado renovado para sincronizar.",
                        error_code="CERTIFICATE_EXPIRED",
                    )

        # ─── 2. Aplica os dados no Tenant e no TenantFiscalConfig (ainda sem commit) ───
        if tenant:
            tenant.cep = eff_cep
            tenant.street = eff_street
            tenant.number = eff_number
            tenant.complement = eff_complement or None
            tenant.neighborhood = eff_neighborhood
            tenant.city = eff_city
            tenant.state = eff_state

        config.cnpj = clean_cnpj
        config.razao_social = clean_razao
        if data.nome_fantasia is not None:
            config.nome_fantasia = data.nome_fantasia.strip() or None
        config.inscricao_estadual = clean_ie
        if data.regime_tributario is not None:
            config.regime_tributario = data.regime_tributario
        if data.codigo_municipio_ibge is not None:
            clean_ibge = only_digits(data.codigo_municipio_ibge)[:7]
            if len(clean_ibge) == 7:
                config.codigo_municipio_ibge = clean_ibge
        config.csc_id = eff_csc_id or None
        if raw_csc_token:
            config.csc_token_encrypted = encrypt_secret(raw_csc_token)
        if data.nfce_serie is not None:
            config.nfce_serie = data.nfce_serie
        if data.nfce_next_number is not None:
            config.nfce_next_number = data.nfce_next_number
        if data.default_cfop is not None:
            config.default_cfop = only_digits(data.default_cfop)[:4] or "5102"
        if data.default_csosn is not None:
            config.default_csosn = only_digits(data.default_csosn)[:4] or "102"
        if data.default_origem is not None:
            config.default_origem = only_digits(data.default_origem)[:1] or "0"
        if data.auto_emit_on_sale is not None:
            config.auto_emit_on_sale = data.auto_emit_on_sale

        # ─── 3. Tudo validado -> sincroniza na Focus NFe e envia o .pfx ───
        address_dict = {
            "street": eff_street,
            "number": eff_number,
            "complement": eff_complement or None,
            "neighborhood": eff_neighborhood,
            "city": eff_city,
            "state": eff_state,
            "cep": eff_cep,
        }
        try:
            sync_res = provider.sync_company(
                config,
                csc_token=eff_csc_token or None,
                tenant_address=address_dict,
            )
            config.focus_company_id = sync_res.external_company_id
            if sync_res.token_homologacao:
                config.focus_token_homologacao_encrypted = encrypt_secret(sync_res.token_homologacao)
            if sync_res.token_producao:
                config.focus_token_producao_encrypted = encrypt_secret(sync_res.token_producao)
            raw_ibge = only_digits(str((sync_res.raw_response or {}).get("codigo_municipio") or ""))
            if len(raw_ibge) == 7 and not config.codigo_municipio_ibge:
                config.codigo_municipio_ibge = raw_ibge

            if pfx_bytes and cert_meta is not None:
                provider.upload_certificate(config, pfx_bytes=pfx_bytes, password=cert_password.strip())
                config.certificate_subject = cert_meta.subject
                config.certificate_uploaded_at = datetime.now(timezone.utc)
                config.certificate_expires_at = cert_meta.expires_at
        except Exception as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="setup_and_sync_config",
            )
            db.rollback()
            raise

        # Sincronização concluída com todos os requisitos válidos -> ativa automaticamente no PDV
        config.is_enabled = True

        db.commit()
        db.refresh(config)
        return self._serialize_config(config, tenant=tenant)

    def update_config(
        self,
        db: Session,
        tenant_id: int,
        data: TenantFiscalConfigUpdate,
    ) -> TenantFiscalConfigResponse:
        config = self.repository.get_or_create_config(db, tenant_id)
        tenant = self.repository.get_tenant(db, tenant_id)

        if data.is_enabled is True and config.addon_status != "active":
            raise FiscalValidationError(
                "Ative primeiro o pacote Cupom Fiscal (NFC-e) em Assinatura antes de habilitar a emissÃ£o.",
                error_code="FISCAL_ADDON_INACTIVE",
            )

        update_fields = data.model_dump(exclude_unset=True)
        raw_csc_token = update_fields.pop("csc_token", None)
        raw_focus_hom_token = update_fields.pop("focus_token_homologacao", None)
        sync_now = bool(update_fields.pop("sync_now", False))

        # Campos de endereÃ§o pertencem ao cadastro da loja (Tenant)
        address_fields = {}
        for addr_key in ("cep", "street", "number", "complement", "neighborhood", "city", "state"):
            if addr_key in update_fields:
                address_fields[addr_key] = update_fields.pop(addr_key)

        if tenant and address_fields:
            for addr_key, addr_val in address_fields.items():
                if addr_key == "cep":
                    cleaned_cep = only_digits(addr_val)[:8] if addr_val else None
                    tenant.cep = cleaned_cep or None
                elif addr_key == "state":
                    cleaned_uf = (addr_val or "").strip().upper()[:2]
                    tenant.state = cleaned_uf or None
                else:
                    cleaned_str = (addr_val or "").strip() if isinstance(addr_val, str) else addr_val
                    setattr(tenant, addr_key, cleaned_str or None)

        if "cnpj" in update_fields and update_fields["cnpj"] is not None:
            update_fields["cnpj"] = only_digits(update_fields["cnpj"])[:14] or None
        if "inscricao_estadual" in update_fields and update_fields["inscricao_estadual"] is not None:
            update_fields["inscricao_estadual"] = only_digits(update_fields["inscricao_estadual"])[:30] or None
        if "codigo_municipio_ibge" in update_fields and update_fields["codigo_municipio_ibge"] is not None:
            update_fields["codigo_municipio_ibge"] = only_digits(update_fields["codigo_municipio_ibge"])[:7] or None
        if "default_cfop" in update_fields and update_fields["default_cfop"] is not None:
            update_fields["default_cfop"] = only_digits(update_fields["default_cfop"])[:4] or "5102"
        if "default_csosn" in update_fields and update_fields["default_csosn"] is not None:
            update_fields["default_csosn"] = only_digits(update_fields["default_csosn"])[:4] or "102"
        if "default_origem" in update_fields and update_fields["default_origem"] is not None:
            update_fields["default_origem"] = only_digits(update_fields["default_origem"])[:1] or "0"

        for field, value in update_fields.items():
            setattr(config, field, value)

        if raw_csc_token is not None and raw_csc_token.strip():
            config.csc_token_encrypted = encrypt_secret(raw_csc_token.strip())
        if raw_focus_hom_token is not None and raw_focus_hom_token.strip():
            config.focus_token_homologacao_encrypted = encrypt_secret(raw_focus_hom_token.strip())

        provider = self.resolve_provider(config)

        # Sincroniza empresa na API /v2/empresas quando is_enabled=True ou sync_now=True,
        # addon ativo e (mock OU reseller token configurado)
        should_sync_company = (
            (config.is_enabled or sync_now)
            and config.addon_status == "active"
            and only_digits(config.cnpj)
            and (config.razao_social or "").strip()
            and (
                provider.provider_name == "mock"
                or bool((settings.FOCUS_NFE_RESELLER_TOKEN or "").strip())
            )
        )
        if should_sync_company:
            address = {
                "street": tenant.street if tenant else None,
                "number": tenant.number if tenant else None,
                "complement": tenant.complement if tenant else None,
                "neighborhood": tenant.neighborhood if tenant else None,
                "city": tenant.city if tenant else None,
                "state": tenant.state if tenant else None,
                "cep": tenant.cep if tenant else None,
            }
            try:
                sync_res = provider.sync_company(
                    config,
                    csc_token=decrypt_secret(config.csc_token_encrypted),
                    tenant_address=address,
                )
                config.focus_company_id = sync_res.external_company_id
                if sync_res.token_homologacao:
                    config.focus_token_homologacao_encrypted = encrypt_secret(sync_res.token_homologacao)
                if sync_res.token_producao:
                    config.focus_token_producao_encrypted = encrypt_secret(sync_res.token_producao)
                raw_ibge = only_digits(str((sync_res.raw_response or {}).get("codigo_municipio") or ""))
                if len(raw_ibge) == 7 and not config.codigo_municipio_ibge:
                    config.codigo_municipio_ibge = raw_ibge
            except Exception as exc:
                report_fiscal_error(
                    exc,
                    tenant_id=tenant_id,
                    provider=provider.provider_name,
                    environment=config.environment,
                    operation="sync_company",
                )
                db.rollback()
                raise

        db.commit()
        db.refresh(config)
        return self._serialize_config(config, tenant=tenant)

    def setup_and_sync_config(
        self,
        db: Session,
        tenant_id: int,
        data: TenantFiscalConfigUpdate,
        *,
        pfx_bytes: bytes | None = None,
        cert_password: str | None = None,
    ) -> TenantFiscalConfigResponse:
        """
        Fluxo atÃ´mico de configuraÃ§Ã£o e sincronizaÃ§Ã£o do Cupom Fiscal (NFC-e):
        1. Valida TODOS os campos obrigatÃ³rios (CNPJ, RazÃ£o Social, IE, EndereÃ§o, CSC e Certificado A1)
           ANTES de qualquer chamada externa ao provedor fiscal;
        2. Valida senha e validade do arquivo .pfx localmente antes de criar/atualizar na Focus NFe;
        3. Sincroniza empresa, envia o certificado (quando fornecido) e ativa automaticamente
           a emissÃ£o no PDV (is_enabled=True).
        """
        config = self.repository.get_or_create_config(db, tenant_id)
        tenant = self.repository.get_tenant(db, tenant_id)

        if config.addon_status != "active":
            raise FiscalValidationError(
                "Ative o mÃ³dulo Cupom Fiscal (NFC-e) antes de sincronizar os dados.",
                error_code="FISCAL_ADDON_INACTIVE",
            )

        provider = self.resolve_provider(config)
        is_mock = provider.provider_name == "mock"

        # â”€â”€â”€ 1. ValidaÃ§Ã£o estrita de todos os campos obrigatÃ³rios ANTES de chamar a Focus NFe â”€â”€â”€
        clean_cnpj = only_digits(data.cnpj if data.cnpj is not None else config.cnpj)[:14]
        if len(clean_cnpj) != 14 or (not is_mock and not is_valid_cnpj(clean_cnpj)):
            raise FiscalValidationError(
                "Informe um CNPJ vÃ¡lido (14 dÃ­gitos) antes de sincronizar.",
                error_code="INVALID_TENANT_CNPJ",
            )

        clean_razao = (data.razao_social if data.razao_social is not None else (config.razao_social or "")).strip()
        if not clean_razao:
            raise FiscalValidationError(
                "Informe a RazÃ£o Social da empresa antes de sincronizar.",
                error_code="MISSING_RAZAO_SOCIAL",
            )

        clean_ie = only_digits(
            data.inscricao_estadual if data.inscricao_estadual is not None else config.inscricao_estadual
        )[:30]
        if not clean_ie:
            raise FiscalValidationError(
                "Informe a InscriÃ§Ã£o Estadual (IE) â€” ela Ã© obrigatÃ³ria pela SEFAZ para emitir NFC-e.",
                error_code="MISSING_IE",
            )

        # EndereÃ§o completo (prioriza o enviado; faz fallback para o endereÃ§o atual do Tenant)
        eff_cep = only_digits(data.cep if data.cep is not None else (tenant.cep if tenant else None))[:8]
        eff_street = (data.street if data.street is not None else (tenant.street if tenant else None) or "").strip()
        eff_number = (data.number if data.number is not None else (tenant.number if tenant else None) or "").strip()
        eff_complement = (
            data.complement if data.complement is not None else (tenant.complement if tenant else None) or ""
        ).strip()
        eff_neighborhood = (
            data.neighborhood if data.neighborhood is not None else (tenant.neighborhood if tenant else None) or ""
        ).strip()
        eff_city = (data.city if data.city is not None else (tenant.city if tenant else None) or "").strip()
        eff_state = (data.state if data.state is not None else (tenant.state if tenant else None) or "").strip().upper()[:2]

        if len(eff_cep) != 8 or not eff_street or not eff_number or not eff_neighborhood or not eff_city or len(eff_state) != 2:
            raise FiscalValidationError(
                "Preencha o endereÃ§o completo da loja (CEP, rua, nÃºmero, bairro, cidade e UF) antes de sincronizar.",
                error_code="MISSING_TENANT_ADDRESS",
            )

        # CSC (ID + Token novo ou jÃ¡ salvo)
        eff_csc_id = (data.csc_id if data.csc_id is not None else (config.csc_id or "")).strip()
        raw_csc_token = (data.csc_token or "").strip()
        existing_csc_token = decrypt_secret(config.csc_token_encrypted)
        eff_csc_token = raw_csc_token or existing_csc_token or ""

        if not is_mock and (not eff_csc_id or not eff_csc_token):
            raise FiscalValidationError(
                "Informe o ID do CSC e o CÃ³digo CSC fornecidos pelo contador/SEFAZ antes de sincronizar.",
                error_code="MISSING_CSC",
            )

        # Certificado Digital A1 (.pfx) â€” valida senha e expiraÃ§Ã£o LOCALMENTE antes de tocar na Focus NFe
        cert_meta = None
        if pfx_bytes:
            if not (cert_password or "").strip():
                raise FiscalValidationError(
                    "Informe a senha do Certificado Digital A1 (.pfx).",
                    error_code="MISSING_CERTIFICATE_PASSWORD",
                )
            cert_meta = inspect_pfx_certificate(pfx_bytes, cert_password.strip())
            if cert_meta.is_expired:
                raise FiscalValidationError(
                    f"O certificado digital enviado venceu em {cert_meta.expires_at.strftime('%d/%m/%Y')}. Utilize um certificado A1 vÃ¡lido.",
                    error_code="CERTIFICATE_EXPIRED",
                )
        elif not is_mock:
            if not config.certificate_uploaded_at:
                raise FiscalValidationError(
                    "Selecione o arquivo do Certificado Digital A1 (.pfx) e digite a senha antes de sincronizar.",
                    error_code="MISSING_CERTIFICATE",
                )
            if config.certificate_expires_at:
                exp = config.certificate_expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= datetime.now(timezone.utc):
                    raise FiscalValidationError(
                        "Seu Certificado Digital A1 estÃ¡ vencido. Envie um certificado renovado para sincronizar.",
                        error_code="CERTIFICATE_EXPIRED",
                    )

        # â”€â”€â”€ 2. Aplica os dados no Tenant e no TenantFiscalConfig (ainda sem commit) â”€â”€â”€
        if tenant:
            tenant.cep = eff_cep
            tenant.street = eff_street
            tenant.number = eff_number
            tenant.complement = eff_complement or None
            tenant.neighborhood = eff_neighborhood
            tenant.city = eff_city
            tenant.state = eff_state

        config.cnpj = clean_cnpj
        config.razao_social = clean_razao
        if data.nome_fantasia is not None:
            config.nome_fantasia = data.nome_fantasia.strip() or None
        config.inscricao_estadual = clean_ie
        if data.regime_tributario is not None:
            config.regime_tributario = data.regime_tributario
        if data.codigo_municipio_ibge is not None:
            clean_ibge = only_digits(data.codigo_municipio_ibge)[:7]
            if len(clean_ibge) == 7:
                config.codigo_municipio_ibge = clean_ibge
        config.csc_id = eff_csc_id or None
        if raw_csc_token:
            config.csc_token_encrypted = encrypt_secret(raw_csc_token)
        if data.nfce_serie is not None:
            config.nfce_serie = data.nfce_serie
        if data.nfce_next_number is not None:
            config.nfce_next_number = data.nfce_next_number
        if data.default_cfop is not None:
            config.default_cfop = only_digits(data.default_cfop)[:4] or "5102"
        if data.default_csosn is not None:
            config.default_csosn = only_digits(data.default_csosn)[:4] or "102"
        if data.default_origem is not None:
            config.default_origem = only_digits(data.default_origem)[:1] or "0"
        if data.auto_emit_on_sale is not None:
            config.auto_emit_on_sale = data.auto_emit_on_sale

        # â”€â”€â”€ 3. Tudo validado -> sincroniza na Focus NFe e envia o .pfx â”€â”€â”€
        address_dict = {
            "street": eff_street,
            "number": eff_number,
            "complement": eff_complement or None,
            "neighborhood": eff_neighborhood,
            "city": eff_city,
            "state": eff_state,
            "cep": eff_cep,
        }
        try:
            sync_res = provider.sync_company(
                config,
                csc_token=eff_csc_token or None,
                tenant_address=address_dict,
            )
            config.focus_company_id = sync_res.external_company_id
            if sync_res.token_homologacao:
                config.focus_token_homologacao_encrypted = encrypt_secret(sync_res.token_homologacao)
            if sync_res.token_producao:
                config.focus_token_producao_encrypted = encrypt_secret(sync_res.token_producao)
            raw_ibge = only_digits(str((sync_res.raw_response or {}).get("codigo_municipio") or ""))
            if len(raw_ibge) == 7 and not config.codigo_municipio_ibge:
                config.codigo_municipio_ibge = raw_ibge

            if pfx_bytes and cert_meta is not None:
                provider.upload_certificate(config, pfx_bytes=pfx_bytes, password=cert_password.strip())
                config.certificate_subject = cert_meta.subject
                config.certificate_uploaded_at = datetime.now(timezone.utc)
                config.certificate_expires_at = cert_meta.expires_at
        except Exception as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="setup_and_sync_config",
            )
            db.rollback()
            raise

        # SincronizaÃ§Ã£o concluÃ­da com todos os requisitos vÃ¡lidos -> ativa automaticamente no PDV
        config.is_enabled = True

        db.commit()
        db.refresh(config)
        return self._serialize_config(config, tenant=tenant)

    def setup_and_sync_config(
        self,
        db: Session,
        tenant_id: int,
        data: TenantFiscalConfigUpdate,
        *,
        pfx_bytes: bytes | None = None,
        cert_password: str | None = None,
    ) -> TenantFiscalConfigResponse:
        """
        Fluxo atômico de configuração e sincronização do Cupom Fiscal (NFC-e):
        1. Valida TODOS os campos obrigatórios (CNPJ, Razão Social, IE, Endereço, CSC e Certificado A1)
           ANTES de qualquer chamada externa ao provedor fiscal;
        2. Valida senha e validade do arquivo .pfx localmente antes de criar/atualizar na Focus NFe;
        3. Sincroniza empresa, envia o certificado (quando fornecido) e ativa automaticamente
           a emissão no PDV (is_enabled=True).
        """
        config = self.repository.get_or_create_config(db, tenant_id)
        tenant = self.repository.get_tenant(db, tenant_id)

        if config.addon_status != "active":
            raise FiscalValidationError(
                "Ative o módulo Cupom Fiscal (NFC-e) antes de sincronizar os dados.",
                error_code="FISCAL_ADDON_INACTIVE",
            )

        provider = self.resolve_provider(config)
        is_mock = provider.provider_name == "mock"

        # ─── 1. Validação estrita de todos os campos obrigatórios ANTES de chamar a Focus NFe ───
        clean_cnpj = only_digits(data.cnpj if data.cnpj is not None else config.cnpj)[:14]
        if len(clean_cnpj) != 14 or (not is_mock and not is_valid_cnpj(clean_cnpj)):
            raise FiscalValidationError(
                "Informe um CNPJ válido (14 dígitos) antes de sincronizar.",
                error_code="INVALID_TENANT_CNPJ",
            )

        clean_razao = (data.razao_social if data.razao_social is not None else (config.razao_social or "")).strip()
        if not clean_razao:
            raise FiscalValidationError(
                "Informe a Razão Social da empresa antes de sincronizar.",
                error_code="MISSING_RAZAO_SOCIAL",
            )

        clean_ie = only_digits(
            data.inscricao_estadual if data.inscricao_estadual is not None else config.inscricao_estadual
        )[:30]
        if not clean_ie:
            raise FiscalValidationError(
                "Informe a Inscrição Estadual (IE) — ela é obrigatória pela SEFAZ para emitir NFC-e.",
                error_code="MISSING_IE",
            )

        # Endereço completo (prioriza o enviado; faz fallback para o endereço atual do Tenant)
        eff_cep = only_digits(data.cep if data.cep is not None else (tenant.cep if tenant else None))[:8]
        eff_street = (data.street if data.street is not None else (tenant.street if tenant else None) or "").strip()
        eff_number = (data.number if data.number is not None else (tenant.number if tenant else None) or "").strip()
        eff_complement = (
            data.complement if data.complement is not None else (tenant.complement if tenant else None) or ""
        ).strip()
        eff_neighborhood = (
            data.neighborhood if data.neighborhood is not None else (tenant.neighborhood if tenant else None) or ""
        ).strip()
        eff_city = (data.city if data.city is not None else (tenant.city if tenant else None) or "").strip()
        eff_state = (data.state if data.state is not None else (tenant.state if tenant else None) or "").strip().upper()[:2]

        if len(eff_cep) != 8 or not eff_street or not eff_number or not eff_neighborhood or not eff_city or len(eff_state) != 2:
            raise FiscalValidationError(
                "Preencha o endereço completo da loja (CEP, rua, número, bairro, cidade e UF) antes de sincronizar.",
                error_code="MISSING_TENANT_ADDRESS",
            )

        # CSC (ID + Token novo ou já salvo)
        eff_csc_id = (data.csc_id if data.csc_id is not None else (config.csc_id or "")).strip()
        raw_csc_token = (data.csc_token or "").strip()
        existing_csc_token = decrypt_secret(config.csc_token_encrypted)
        eff_csc_token = raw_csc_token or existing_csc_token or ""

        if not is_mock and (not eff_csc_id or not eff_csc_token):
            raise FiscalValidationError(
                "Informe o ID do CSC e o Código CSC fornecidos pelo contador/SEFAZ antes de sincronizar.",
                error_code="MISSING_CSC",
            )

        # Certificado Digital A1 (.pfx) — valida senha e expiração LOCALMENTE antes de tocar na Focus NFe
        cert_meta = None
        if pfx_bytes:
            if not (cert_password or "").strip():
                raise FiscalValidationError(
                    "Informe a senha do Certificado Digital A1 (.pfx).",
                    error_code="MISSING_CERTIFICATE_PASSWORD",
                )
            cert_meta = inspect_pfx_certificate(pfx_bytes, cert_password.strip())
            if cert_meta.is_expired:
                raise FiscalValidationError(
                    f"O certificado digital enviado venceu em {cert_meta.expires_at.strftime('%d/%m/%Y')}. Utilize um certificado A1 válido.",
                    error_code="CERTIFICATE_EXPIRED",
                )
        elif not is_mock:
            if not config.certificate_uploaded_at:
                raise FiscalValidationError(
                    "Selecione o arquivo do Certificado Digital A1 (.pfx) e digite a senha antes de sincronizar.",
                    error_code="MISSING_CERTIFICATE",
                )
            if config.certificate_expires_at:
                exp = config.certificate_expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= datetime.now(timezone.utc):
                    raise FiscalValidationError(
                        "Seu Certificado Digital A1 está vencido. Envie um certificado renovado para sincronizar.",
                        error_code="CERTIFICATE_EXPIRED",
                    )

        # ─── 2. Aplica os dados no Tenant e no TenantFiscalConfig (ainda sem commit) ───
        if tenant:
            tenant.cep = eff_cep
            tenant.street = eff_street
            tenant.number = eff_number
            tenant.complement = eff_complement or None
            tenant.neighborhood = eff_neighborhood
            tenant.city = eff_city
            tenant.state = eff_state

        config.cnpj = clean_cnpj
        config.razao_social = clean_razao
        if data.nome_fantasia is not None:
            config.nome_fantasia = data.nome_fantasia.strip() or None
        config.inscricao_estadual = clean_ie
        if data.regime_tributario is not None:
            config.regime_tributario = data.regime_tributario
        if data.codigo_municipio_ibge is not None:
            clean_ibge = only_digits(data.codigo_municipio_ibge)[:7]
            if len(clean_ibge) == 7:
                config.codigo_municipio_ibge = clean_ibge
        config.csc_id = eff_csc_id or None
        if raw_csc_token:
            config.csc_token_encrypted = encrypt_secret(raw_csc_token)
        if data.nfce_serie is not None:
            config.nfce_serie = data.nfce_serie
        if data.nfce_next_number is not None:
            config.nfce_next_number = data.nfce_next_number
        if data.default_cfop is not None:
            config.default_cfop = only_digits(data.default_cfop)[:4] or "5102"
        if data.default_csosn is not None:
            config.default_csosn = only_digits(data.default_csosn)[:4] or "102"
        if data.default_origem is not None:
            config.default_origem = only_digits(data.default_origem)[:1] or "0"
        if data.auto_emit_on_sale is not None:
            config.auto_emit_on_sale = data.auto_emit_on_sale

        # ─── 3. Tudo validado -> sincroniza na Focus NFe e envia o .pfx ───
        address_dict = {
            "street": eff_street,
            "number": eff_number,
            "complement": eff_complement or None,
            "neighborhood": eff_neighborhood,
            "city": eff_city,
            "state": eff_state,
            "cep": eff_cep,
        }
        try:
            sync_res = provider.sync_company(
                config,
                csc_token=eff_csc_token or None,
                tenant_address=address_dict,
            )
            config.focus_company_id = sync_res.external_company_id
            if sync_res.token_homologacao:
                config.focus_token_homologacao_encrypted = encrypt_secret(sync_res.token_homologacao)
            if sync_res.token_producao:
                config.focus_token_producao_encrypted = encrypt_secret(sync_res.token_producao)
            raw_ibge = only_digits(str((sync_res.raw_response or {}).get("codigo_municipio") or ""))
            if len(raw_ibge) == 7 and not config.codigo_municipio_ibge:
                config.codigo_municipio_ibge = raw_ibge

            if pfx_bytes and cert_meta is not None:
                provider.upload_certificate(config, pfx_bytes=pfx_bytes, password=cert_password.strip())
                config.certificate_subject = cert_meta.subject
                config.certificate_uploaded_at = datetime.now(timezone.utc)
                config.certificate_expires_at = cert_meta.expires_at
        except Exception as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="setup_and_sync_config",
            )
            db.rollback()
            raise

        # Sincronização concluída com todos os requisitos válidos -> ativa automaticamente no PDV
        config.is_enabled = True

        db.commit()
        db.refresh(config)
        return self._serialize_config(config, tenant=tenant)

    def upload_certificate(
        self,
        db: Session,
        tenant_id: int,
        *,
        pfx_bytes: bytes,
        password: str,
    ) -> FiscalCertificateUploadResponse:
        config = self.repository.get_or_create_config(db, tenant_id)
        if config.addon_status != "active":
            raise FiscalValidationError(
                "Ative o mÃ³dulo Cupom Fiscal (NFC-e) antes de enviar o certificado digital.",
                error_code="FISCAL_ADDON_INACTIVE",
            )

        meta = inspect_pfx_certificate(pfx_bytes, password)
        if meta.is_expired:
            raise FiscalValidationError(
                f"O certificado digital enviado venceu em {meta.expires_at.strftime('%d/%m/%Y')}. Utilize um certificado A1 vÃ¡lido.",
                error_code="CERTIFICATE_EXPIRED",
            )

        provider = self.resolve_provider(config)
        synced = False
        try:
            provider.upload_certificate(config, pfx_bytes=pfx_bytes, password=password)
            synced = True
        except Exception as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="upload_certificate",
            )
            raise

        now_utc = datetime.now(timezone.utc)
        config.certificate_subject = meta.subject
        config.certificate_uploaded_at = now_utc
        config.certificate_expires_at = meta.expires_at

        db.commit()
        db.refresh(config)

        days_remaining = max(0, (meta.expires_at - now_utc).days)
        return FiscalCertificateUploadResponse(
            certificate_subject=meta.subject,
            certificate_uploaded_at=now_utc,
            certificate_expires_at=meta.expires_at,
            certificate_days_remaining=days_remaining,
            synced_with_provider=synced,
        )

    # â”€â”€â”€ EmissÃ£o de NFC-e (Desacoplada da Venda, Idempotente, com Fallback) â”€â”€â”€

    def emit_nfce_for_sale(
        self,
        db: Session,
        tenant_id: int,
        sale_id: int,
        *,
        customer_cpf: str | None = None,
    ) -> FiscalDocumentResponse:
        sale = self.repository.get_sale_for_update(db, tenant_id, sale_id)
        if not sale:
            raise FiscalNotFoundError("Venda nÃ£o encontrada.")

        existing = self.repository.get_active_document_for_sale(db, tenant_id, sale_id)
        if existing:
            if existing.status == "authorized":
                return self._serialize_document(existing)
            raise FiscalConflictError(
                f"JÃ¡ existe um cupom fiscal em andamento ({existing.status}) para esta venda.",
                error_code="FISCAL_DOCUMENT_ALREADY_ACTIVE",
                details={"fiscal_document_id": existing.id, "status": existing.status},
            )

        config = self.repository.get_config(db, tenant_id)
        provider = self.resolve_provider(config)
        env = config.environment if config else "homologacao"

        # Auto-preenche CPF do cliente se nÃ£o foi passado explicitamente
        effective_cpf = customer_cpf
        if not effective_cpf and sale.client and sale.client.document:
            effective_cpf = sale.client.document

        product_ids = [
            item.item_id
            for item in (sale.items or [])
            if item.item_type == "product" and getattr(item, "status", "active") == "active"
        ]
        products_by_id = self.repository.get_products_by_ids(db, tenant_id, product_ids)

        try:
            prepared = prepare_nfce_payload(
                sale=sale,
                products_by_id=products_by_id,
                config=config,
                customer_cpf=effective_cpf,
                effective_provider=provider.provider_name,
            )
        except FiscalValidationError as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=env,
                operation="emit_nfce_validation",
                sale_id=sale_id,
            )
            raise

        assert config is not None
        attempt_number = self.repository.count_documents_for_sale(db, tenant_id, sale_id) + 1
        ref = f"dp-t{tenant_id}-s{sale_id}-a{attempt_number}"

        doc = FiscalDocument(
            tenant_id=tenant_id,
            sale_id=sale_id,
            ref=ref,
            model="65",
            environment=config.environment,
            provider=provider.provider_name,
            status="pending",
            serie=config.nfce_serie,
            total_products_amount=float(prepared.net_products_total),
            discount_amount=float(prepared.products_discount),
            customer_cpf=prepared.customer_cpf,
            attempt_count=1,
        )
        db.add(doc)
        db.flush()

        self.repository.add_event(
            db,
            document_id=doc.id,
            tenant_id=tenant_id,
            event_type="emit_requested",
            details={
                "ref": ref,
                "provider": provider.provider_name,
                "environment": config.environment,
                "items_count": len(prepared.items),
                "net_products_total": float(prepared.net_products_total),
            },
        )
        db.commit()

        return self._dispatch_emission(
            db,
            doc=doc,
            config=config,
            provider=provider,
            prepared=prepared,
        )

    def _dispatch_emission(
        self,
        db: Session,
        *,
        doc: FiscalDocument,
        config: TenantFiscalConfig,
        provider: FiscalProvider,
        prepared: Any,
    ) -> FiscalDocumentResponse:
        company_token = self._get_company_token(config)
        add_fiscal_breadcrumb(
            "Disparando emissÃ£o de NFC-e",
            operation="emit_nfce",
            provider=provider.provider_name,
            data={"ref": doc.ref, "sale_id": doc.sale_id},
        )

        try:
            result = provider.emit_nfce(
                ref=doc.ref,
                config=config,
                payload=prepared,
                company_token=company_token,
            )
            self._apply_emission_result(db, doc=doc, config=config, result=result)
            db.commit()
            db.refresh(doc)
            return self._serialize_document(doc)

        except FiscalSefazRejectionError as exc:
            doc.status = "rejected"
            doc.sefaz_status_code = exc.sefaz_status_code
            doc.sefaz_message = exc.sefaz_message
            doc.error_code = exc.error_code
            doc.error_message = exc.message
            doc.next_retry_at = None
            doc.raw_response_payload = sanitize_fiscal_payload(exc.details)
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="rejected",
                details={
                    "sefaz_status_code": exc.sefaz_status_code,
                    "sefaz_message": exc.sefaz_message,
                },
            )
            db.commit()
            db.refresh(doc)

            report_fiscal_error(
                exc,
                tenant_id=doc.tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="emit_nfce",
                sale_id=doc.sale_id,
                document_id=doc.id,
                ref=doc.ref,
            )
            return self._serialize_document(doc)

        except (FiscalTimeoutError, FiscalProviderUnavailableError) as exc:
            backoff_min = RETRY_BACKOFF_MINUTES[min(doc.attempt_count - 1, len(RETRY_BACKOFF_MINUTES) - 1)]
            doc.status = "error"
            doc.error_code = exc.error_code
            doc.error_message = exc.message
            doc.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=backoff_min)
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="provider_timeout" if isinstance(exc, FiscalTimeoutError) else "provider_unavailable",
                details={
                    "error_code": exc.error_code,
                    "message": exc.message,
                    "next_retry_minutes": backoff_min,
                },
            )
            db.commit()
            db.refresh(doc)

            report_fiscal_error(
                exc,
                tenant_id=doc.tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="emit_nfce",
                sale_id=doc.sale_id,
                document_id=doc.id,
                ref=doc.ref,
            )
            return self._serialize_document(doc)

        except FiscalAuthError as exc:
            doc.status = "error"
            doc.error_code = exc.error_code
            doc.error_message = exc.message
            doc.next_retry_at = None  # NÃ£o faz retry automÃ¡tico em falha de autenticaÃ§Ã£o
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="auth_error",
                details={"error_code": exc.error_code, "message": exc.message},
            )
            db.commit()
            db.refresh(doc)

            report_fiscal_error(
                exc,
                tenant_id=doc.tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="emit_nfce",
                sale_id=doc.sale_id,
                document_id=doc.id,
                ref=doc.ref,
            )
            return self._serialize_document(doc)

        except Exception as exc:
            doc.status = "error"
            doc.error_code = "UNEXPECTED_FISCAL_ERROR"
            doc.error_message = "Erro inesperado ao emitir o cupom fiscal. Nossa equipe foi notificada e vocÃª pode tentar novamente."
            doc.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="unexpected_error",
                details={"error_type": type(exc).__name__},
            )
            db.commit()
            db.refresh(doc)

            report_fiscal_error(
                exc,
                tenant_id=doc.tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="emit_nfce",
                sale_id=doc.sale_id,
                document_id=doc.id,
                ref=doc.ref,
            )
            return self._serialize_document(doc)

    # â”€â”€â”€ Retry / ReconciliaÃ§Ã£o â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def retry_document(
        self,
        db: Session,
        tenant_id: int,
        document_id: int,
        *,
        customer_cpf: str | None = None,
    ) -> FiscalDocumentResponse:
        doc = self.repository.get_document(db, tenant_id, document_id)
        if not doc:
            raise FiscalNotFoundError()

        if doc.status == "authorized":
            return self._serialize_document(doc)
        if doc.status == "cancelled":
            raise FiscalValidationError("NÃ£o Ã© possÃ­vel reenviar um cupom jÃ¡ cancelado.")

        config = self.repository.get_config(db, tenant_id)
        provider = self.resolve_provider(config)

        # Se estava em processing/error, primeiro tenta reconciliar por ref (idempotÃªncia!)
        if doc.status in ("processing", "error") and config:
            doc.attempt_count += 1
            try:
                query_res = provider.query_nfce(
                    ref=doc.ref,
                    config=config,
                    company_token=self._get_company_token(config),
                )
                self._apply_emission_result(db, doc=doc, config=config, result=query_res)
                self.repository.add_event(
                    db,
                    document_id=doc.id,
                    tenant_id=tenant_id,
                    event_type="reconciled",
                    details={"status": doc.status, "attempt": doc.attempt_count},
                )
                db.commit()
                db.refresh(doc)
                return self._serialize_document(doc)
            except (FiscalTimeoutError, FiscalProviderUnavailableError) as exc:
                backoff_min = RETRY_BACKOFF_MINUTES[min(doc.attempt_count - 1, len(RETRY_BACKOFF_MINUTES) - 1)]
                doc.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=backoff_min)
                doc.error_code = exc.error_code
                doc.error_message = exc.message
                db.commit()
                db.refresh(doc)
                report_fiscal_error(
                    exc,
                    tenant_id=tenant_id,
                    provider=provider.provider_name,
                    environment=config.environment,
                    operation="retry_reconcile",
                    sale_id=doc.sale_id,
                    document_id=doc.id,
                    ref=doc.ref,
                )
                return self._serialize_document(doc)
            except Exception:
                # Se nÃ£o encontrou no provedor ou estava rejeitado, cai para nova tentativa limpa abaixo
                pass

        # Para documentos rejeitados (ex.: usuÃ¡rio corrigiu NCM), cria uma nova tentativa limpa com novo ref
        effective_cpf = customer_cpf if customer_cpf is not None else doc.customer_cpf
        return self.emit_nfce_for_sale(
            db,
            tenant_id,
            doc.sale_id,
            customer_cpf=effective_cpf,
        )

    def reconcile_pending_documents(self, db: Session) -> FiscalReconcileSummaryResponse:
        now_utc = datetime.now(timezone.utc)
        pending_docs = self.repository.list_pending_for_reconciliation(
            db,
            now_utc=now_utc,
            max_attempts=MAX_AUTO_RETRIES,
        )

        checked = 0
        authorized = 0
        rejected = 0
        still_pending = 0
        errors = 0

        for doc in pending_docs:
            checked += 1
            config = self.repository.get_config(db, doc.tenant_id)
            if not config or not config.is_enabled:
                continue

            provider = self.resolve_provider(config)
            doc.attempt_count += 1
            try:
                res = provider.query_nfce(
                    ref=doc.ref,
                    config=config,
                    company_token=self._get_company_token(config),
                )
                self._apply_emission_result(db, doc=doc, config=config, result=res)
                self.repository.add_event(
                    db,
                    document_id=doc.id,
                    tenant_id=doc.tenant_id,
                    event_type="cron_reconciled",
                    details={"status": doc.status},
                )
                db.commit()
                if doc.status == "authorized":
                    authorized += 1
                else:
                    still_pending += 1
            except FiscalSefazRejectionError as exc:
                doc.status = "rejected"
                doc.sefaz_status_code = exc.sefaz_status_code
                doc.sefaz_message = exc.sefaz_message
                doc.error_code = exc.error_code
                doc.error_message = exc.message
                doc.next_retry_at = None
                db.commit()
                rejected += 1
            except Exception as exc:
                backoff_min = RETRY_BACKOFF_MINUTES[min(doc.attempt_count - 1, len(RETRY_BACKOFF_MINUTES) - 1)]
                doc.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=backoff_min)
                db.commit()
                errors += 1
                report_fiscal_error(
                    exc,
                    tenant_id=doc.tenant_id,
                    provider=provider.provider_name,
                    environment=config.environment,
                    operation="cron_reconcile",
                    sale_id=doc.sale_id,
                    document_id=doc.id,
                    ref=doc.ref,
                )

        return FiscalReconcileSummaryResponse(
            checked=checked,
            authorized=authorized,
            rejected=rejected,
            still_pending=still_pending,
            errors=errors,
        )

    # â”€â”€â”€ Cancelamento de NFC-e â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def cancel_document(
        self,
        db: Session,
        tenant_id: int,
        document_id: int,
        *,
        reason: str,
    ) -> FiscalDocumentResponse:
        doc = self.repository.get_document(db, tenant_id, document_id)
        if not doc:
            raise FiscalNotFoundError()

        if doc.status == "cancelled":
            return self._serialize_document(doc)

        if doc.status != "authorized":
            raise FiscalValidationError(
                "Apenas cupons fiscais autorizados podem ser cancelados.",
                error_code="INVALID_STATUS_FOR_CANCEL",
            )

        clean_reason = (reason or "").strip()
        if len(clean_reason) < 15:
            raise FiscalValidationError(
                "A justificativa de cancelamento da NFC-e deve ter no mÃ­nimo 15 caracteres (exigÃªncia da SEFAZ).",
                error_code="CANCEL_REASON_TOO_SHORT",
            )

        if doc.authorized_at:
            auth_dt = doc.authorized_at
            if auth_dt.tzinfo is None:
                auth_dt = auth_dt.replace(tzinfo=timezone.utc)
            elapsed = datetime.now(timezone.utc) - auth_dt
            if elapsed > timedelta(minutes=CANCEL_WINDOW_MINUTES):
                raise FiscalValidationError(
                    f"Prazo de cancelamento da NFC-e excedido ({CANCEL_WINDOW_MINUTES} minutos apÃ³s a autorizaÃ§Ã£o). "
                    "Para estornar apÃ³s este prazo, emita uma nota de devoluÃ§Ã£o.",
                    error_code="CANCEL_WINDOW_EXCEEDED",
                )

        config = self.repository.get_config(db, tenant_id)
        if not config:
            raise FiscalValidationError("ConfiguraÃ§Ã£o fiscal do tenant nÃ£o encontrada.")

        provider = self.resolve_provider(config)
        self.repository.add_event(
            db,
            document_id=doc.id,
            tenant_id=tenant_id,
            event_type="cancel_requested",
            details={"reason": clean_reason},
        )
        db.commit()

        try:
            cancel_res = provider.cancel_nfce(
                ref=doc.ref,
                reason=clean_reason,
                config=config,
                company_token=self._get_company_token(config),
            )
            doc.status = "cancelled"
            doc.cancel_reason = clean_reason
            doc.cancelled_at = cancel_res.cancelled_at or datetime.now(timezone.utc)
            doc.sefaz_status_code = cancel_res.sefaz_status_code
            doc.sefaz_message = cancel_res.sefaz_message
            doc.cancel_xml_url = cancel_res.cancel_xml_url
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=tenant_id,
                event_type="cancelled",
                details={
                    "sefaz_status_code": cancel_res.sefaz_status_code,
                    "sefaz_message": cancel_res.sefaz_message,
                },
            )
            db.commit()
            db.refresh(doc)
            return self._serialize_document(doc)
        except Exception as exc:
            report_fiscal_error(
                exc,
                tenant_id=tenant_id,
                provider=provider.provider_name,
                environment=config.environment,
                operation="cancel_nfce",
                sale_id=doc.sale_id,
                document_id=doc.id,
                ref=doc.ref,
            )
            raise

    # â”€â”€â”€ Webhook AssÃ­ncrono Focus NFe â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def handle_focus_webhook(
        self,
        db: Session,
        payload: dict[str, Any],
        *,
        provided_secret: str | None = None,
    ) -> dict[str, Any]:
        expected_secret = (settings.FOCUS_NFE_WEBHOOK_SECRET or "").strip()
        if expected_secret:
            if not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
                raise FiscalAuthError("Assinatura/segredo do webhook Focus NFe invÃ¡lido.")

        ref = str(payload.get("ref") or "").strip()
        if not ref:
            raise FiscalValidationError("Webhook Focus NFe sem campo 'ref'.")

        doc = self.repository.get_document_by_ref(db, ref)
        if not doc:
            return {"status": "ignored", "reason": "document_not_found", "ref": ref}

        raw_status = str(payload.get("status") or "").lower()
        sefaz_code = str(payload.get("status_sefaz") or "") or None
        sefaz_msg = payload.get("mensagem_sefaz") or payload.get("mensagem")

        if raw_status == "autorizado":
            chave_raw = str(payload.get("chave_nfe") or "")
            chave = only_digits(chave_raw)[-44:] if chave_raw else doc.chave_acesso
            doc.status = "authorized"
            doc.chave_acesso = chave
            doc.numero = int(payload["numero"]) if payload.get("numero") is not None else doc.numero
            doc.serie = int(payload["serie"]) if payload.get("serie") is not None else doc.serie
            doc.protocolo = str(payload.get("protocolo") or "") or doc.protocolo
            doc.sefaz_status_code = sefaz_code or "100"
            doc.sefaz_message = sefaz_msg
            doc.error_code = None
            doc.error_message = None
            doc.next_retry_at = None
            doc.authorized_at = doc.authorized_at or datetime.now(timezone.utc)
            if payload.get("caminho_danfe"):
                doc.danfe_url = payload["caminho_danfe"]
            if payload.get("caminho_xml_nota_fiscal"):
                doc.xml_url = payload["caminho_xml_nota_fiscal"]
            if payload.get("qrcode_url"):
                doc.qrcode_url = payload["qrcode_url"]

        elif raw_status == "erro_autorizacao":
            doc.status = "rejected"
            doc.sefaz_status_code = sefaz_code
            doc.sefaz_message = sefaz_msg
            doc.error_code = "SEFAZ_REJECTION"
            doc.error_message = translate_sefaz_message(sefaz_code, sefaz_msg)
            doc.next_retry_at = None

        elif raw_status == "cancelado":
            doc.status = "cancelled"
            doc.sefaz_status_code = sefaz_code or "135"
            doc.sefaz_message = sefaz_msg
            doc.cancelled_at = doc.cancelled_at or datetime.now(timezone.utc)
            if payload.get("caminho_xml_cancelamento"):
                doc.cancel_xml_url = payload["caminho_xml_cancelamento"]

        doc.raw_response_payload = sanitize_fiscal_payload(payload)
        self.repository.add_event(
            db,
            document_id=doc.id,
            tenant_id=doc.tenant_id,
            event_type="webhook_received",
            details={"raw_status": raw_status, "sefaz_status_code": sefaz_code},
        )
        db.commit()
        return {"status": "processed", "document_id": doc.id, "document_status": doc.status}

    # â”€â”€â”€ Consultas e SerializaÃ§Ã£o â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def list_documents(
        self,
        db: Session,
        tenant_id: int,
        *,
        status: str | None = None,
        sale_id: int | None = None,
        start_date=None,
        end_date=None,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[list[FiscalDocumentResponse], int]:
        docs, total = self.repository.list_documents(
            db,
            tenant_id,
            status=status,
            sale_id=sale_id,
            start_date=start_date,
            end_date=end_date,
            skip=skip,
            limit=limit,
        )
        return [self._serialize_document(d) for d in docs], total

    def get_document_detail(
        self,
        db: Session,
        tenant_id: int,
        document_id: int,
    ) -> FiscalDocumentDetailResponse:
        doc = self.repository.get_document(db, tenant_id, document_id, with_events=True)
        if not doc:
            raise FiscalNotFoundError()
        base = self._serialize_document(doc)
        return FiscalDocumentDetailResponse(
            **base.model_dump(),
            events=doc.events,
        )

    def get_latest_for_sale(
        self,
        db: Session,
        tenant_id: int,
        sale_id: int,
    ) -> FiscalDocumentResponse | None:
        doc = self.repository.get_latest_document_for_sale(db, tenant_id, sale_id)
        if not doc:
            return None
        return self._serialize_document(doc)

    def _apply_emission_result(
        self,
        db: Session,
        *,
        doc: FiscalDocument,
        config: TenantFiscalConfig,
        result: EmissionResult,
    ) -> None:
        doc.status = result.status
        doc.numero = result.numero if result.numero is not None else doc.numero
        doc.serie = result.serie if result.serie is not None else doc.serie
        doc.chave_acesso = result.chave_acesso or doc.chave_acesso
        doc.protocolo = result.protocolo or doc.protocolo
        doc.danfe_url = result.danfe_url or doc.danfe_url
        doc.xml_url = result.xml_url or doc.xml_url
        doc.qrcode_url = result.qrcode_url or doc.qrcode_url
        doc.sefaz_status_code = result.sefaz_status_code or doc.sefaz_status_code
        doc.sefaz_message = result.sefaz_message or doc.sefaz_message
        doc.error_code = None
        doc.error_message = None
        if result.raw_request:
            doc.raw_request_payload = sanitize_fiscal_payload(result.raw_request)
        if result.raw_response:
            doc.raw_response_payload = sanitize_fiscal_payload(result.raw_response)

        if result.status == "authorized":
            doc.authorized_at = result.authorized_at or datetime.now(timezone.utc)
            doc.next_retry_at = None
            if result.numero is not None and result.numero >= (config.nfce_next_number or 1):
                config.nfce_next_number = result.numero + 1
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="authorized",
                details={
                    "numero": doc.numero,
                    "serie": doc.serie,
                    "chave_acesso": doc.chave_acesso,
                    "protocolo": doc.protocolo,
                },
            )
        elif result.status == "processing":
            doc.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=1)
            self.repository.add_event(
                db,
                document_id=doc.id,
                tenant_id=doc.tenant_id,
                event_type="processing",
                details={"sefaz_status_code": doc.sefaz_status_code},
            )

    def _get_company_token(self, config: TenantFiscalConfig) -> str | None:
        if config.environment == "producao":
            return decrypt_secret(config.focus_token_producao_encrypted)
        return decrypt_secret(config.focus_token_homologacao_encrypted)

    def _serialize_config(
        self,
        config: TenantFiscalConfig,
        *,
        tenant: Any | None = None,
    ) -> TenantFiscalConfigResponse:
        provider = self.resolve_provider(config)
        decrypted_csc = decrypt_secret(config.csc_token_encrypted)
        decrypted_focus_hom = decrypt_secret(config.focus_token_homologacao_encrypted)
        now_utc = datetime.now(timezone.utc)

        days_remaining: int | None = None
        if config.certificate_expires_at:
            exp = config.certificate_expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            days_remaining = (exp - now_utc).days

        missing: list[str] = []
        try:
            validate_tenant_fiscal_ready(config, effective_provider=provider.provider_name)
        except FiscalValidationError as exc:
            missing.append(exc.message)

        # PrÃ©-preenche CNPJ e RazÃ£o Social a partir do cadastro da loja se ainda vazios
        tenant_doc = only_digits(tenant.document) if tenant and tenant.document else ""
        effective_cnpj = config.cnpj or (tenant_doc if len(tenant_doc) == 14 else None)
        effective_razao = config.razao_social or (tenant.name if tenant else None)

        return TenantFiscalConfigResponse(
            tenant_id=config.tenant_id,
            addon_package_id=config.addon_package_id,
            addon_status=config.addon_status,
            addon_price_cents=config.addon_price_cents,
            addon_activated_at=config.addon_activated_at,
            is_enabled=config.is_enabled,
            environment=config.environment,
            effective_provider=provider.provider_name,
            provider_override=config.provider_override,
            cnpj=effective_cnpj,
            razao_social=effective_razao,
            nome_fantasia=config.nome_fantasia,
            inscricao_estadual=config.inscricao_estadual,
            regime_tributario=config.regime_tributario,
            codigo_municipio_ibge=config.codigo_municipio_ibge,
            cep=tenant.cep if tenant else None,
            street=tenant.street if tenant else None,
            number=tenant.number if tenant else None,
            complement=tenant.complement if tenant else None,
            neighborhood=tenant.neighborhood if tenant else None,
            city=tenant.city if tenant else None,
            state=tenant.state if tenant else None,
            csc_id=config.csc_id,
            csc_token_masked=mask_secret(decrypted_csc),
            has_csc_token=bool(decrypted_csc),
            has_certificate=bool(config.certificate_uploaded_at),
            certificate_subject=config.certificate_subject,
            certificate_uploaded_at=config.certificate_uploaded_at,
            certificate_expires_at=config.certificate_expires_at,
            certificate_days_remaining=days_remaining,
            focus_company_synced=bool(config.focus_company_id),
            has_focus_token_homologacao=bool(decrypted_focus_hom),
            focus_token_homologacao_masked=mask_secret(decrypted_focus_hom),
            nfce_serie=config.nfce_serie,
            nfce_next_number=config.nfce_next_number,
            auto_emit_on_sale=config.auto_emit_on_sale,
            default_cfop=config.default_cfop,
            default_csosn=config.default_csosn,
            default_origem=config.default_origem,
            is_ready_to_emit=len(missing) == 0,
            missing_requirements=missing,
            created_at=config.created_at,
            updated_at=config.updated_at,
        )

    def _serialize_document(self, doc: FiscalDocument) -> FiscalDocumentResponse:
        now_utc = datetime.now(timezone.utc)
        can_cancel = False
        if doc.status == "authorized":
            if doc.authorized_at:
                auth_dt = doc.authorized_at
                if auth_dt.tzinfo is None:
                    auth_dt = auth_dt.replace(tzinfo=timezone.utc)
                can_cancel = (now_utc - auth_dt) <= timedelta(minutes=CANCEL_WINDOW_MINUTES)
            else:
                can_cancel = True

        can_retry = doc.status in ("rejected", "error", "processing")

        return FiscalDocumentResponse(
            id=doc.id,
            tenant_id=doc.tenant_id,
            sale_id=doc.sale_id,
            ref=doc.ref,
            model=doc.model,
            environment=doc.environment,
            provider=doc.provider,
            status=doc.status,
            numero=doc.numero,
            serie=doc.serie,
            chave_acesso=doc.chave_acesso,
            protocolo=doc.protocolo,
            total_products_amount=float(doc.total_products_amount or 0),
            discount_amount=float(doc.discount_amount or 0),
            customer_cpf=doc.customer_cpf,
            danfe_url=doc.danfe_url or (f"/api/v1/fiscal/documents/{doc.id}/danfe" if doc.provider == "mock" and doc.status in ("authorized", "cancelled") else None),
            xml_url=doc.xml_url,
            qrcode_url=doc.qrcode_url,
            cancel_xml_url=doc.cancel_xml_url,
            sefaz_status_code=doc.sefaz_status_code,
            sefaz_message=doc.sefaz_message,
            error_code=doc.error_code,
            error_message=doc.error_message,
            attempt_count=doc.attempt_count,
            next_retry_at=doc.next_retry_at,
            authorized_at=doc.authorized_at,
            cancelled_at=doc.cancelled_at,
            cancel_reason=doc.cancel_reason,
            created_at=doc.created_at,
            updated_at=doc.updated_at,
            can_cancel=can_cancel,
            can_retry=can_retry,
        )
