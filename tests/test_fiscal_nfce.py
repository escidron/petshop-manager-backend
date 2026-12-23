from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
import pytest
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.modules.fiscal.crypto import decrypt_secret, encrypt_secret
from app.modules.fiscal.exceptions import (
    FiscalAuthError,
    FiscalValidationError,
)
from app.modules.fiscal.models import FiscalDocument, FiscalEventLog, TenantFiscalConfig
from app.modules.fiscal.providers.mock_provider import MockFiscalProvider, render_mock_danfe_html
from app.modules.fiscal.schemas import TenantFiscalConfigUpdate
from app.modules.fiscal.service import FiscalService
from app.modules.products.models import Product
from app.modules.sales.models import Sale, SaleItem, SalePayment
from app.modules.tenants.models import Tenant
from app.utils.timezone import get_brazil_today


@pytest.fixture(autouse=True)
def isolate_fiscal_env_and_state(db: Session, tenant_id: int, monkeypatch):
    """
    Garante que os testes fiscais nunca chamem a Focus NFe real por causa do .env local
    e sempre iniciem sem configuração fiscal prévia na transação isolada (com rollback).
    """
    monkeypatch.setattr(settings, "FISCAL_PROVIDER", "mock")
    monkeypatch.setattr(settings, "FISCAL_ENVIRONMENT", "homologacao")
    monkeypatch.setattr(settings, "FOCUS_NFE_RESELLER_TOKEN", "")
    db.query(TenantFiscalConfig).filter(TenantFiscalConfig.tenant_id == tenant_id).delete()
    db.flush()


def _generate_test_pfx(
    *,
    password: str = "secret123",
    days_valid: int = 365,
    cn: str = "PETSHOP PILOTO LTDA:11222333000181",
) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.now(timezone.utc)
    if days_valid >= 0:
        not_before = now - timedelta(days=1)
        not_after = now + timedelta(days=days_valid)
    else:
        not_before = now + timedelta(days=days_valid - 30)
        not_after = now + timedelta(days=days_valid)

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(
        name=b"test-a1",
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=serialization.BestAvailableEncryption(password.encode("utf-8")),
    )


def _setup_ready_fiscal_config(db: Session, tenant_id: int) -> TenantFiscalConfig:
    service = FiscalService()
    service.activate_addon(db, tenant_id, package_id="nfce_starter")
    service.update_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(
            is_enabled=True,
            environment="homologacao",
            provider_override="mock",
            cnpj="11222333000181",
            razao_social="PETSHOP PILOTO LTDA",
            nome_fantasia="Petshop Piloto",
            inscricao_estadual="110042490114",
            regime_tributario=1,
            codigo_municipio_ibge="3550308",
            csc_id="000001",
            csc_token="ABCD-1234-EFGH-5678",
            nfce_serie=1,
            nfce_next_number=1,
        ),
    )
    return db.query(TenantFiscalConfig).filter(TenantFiscalConfig.tenant_id == tenant_id).one()


def _create_product(
    db: Session,
    tenant_id: int,
    *,
    name: str = "Ração Golden 15kg",
    price: float = 150.0,
    ncm: str | None = "23091000",
    cfop: str | None = "5405",
    csosn: str | None = "500",
    origem: str | None = "0",
) -> Product:
    prod = Product(
        tenant_id=tenant_id,
        name=name,
        price=price,
        quantity=50.0,
        ncm=ncm,
        cfop=cfop,
        csosn=csosn,
        origem=origem,
        unit="UN",
        is_active=True,
    )
    db.add(prod)
    db.flush()
    return prod


def _create_sale(
    db: Session,
    tenant_id: int,
    *,
    items: list[dict],
    payments: list[dict],
    discount_amount: float = 0.0,
    total_amount: float,
    status: str = "completed",
) -> Sale:
    sale = Sale(
        tenant_id=tenant_id,
        total_amount=total_amount,
        discount_amount=discount_amount,
        payment_method=payments[0]["payment_method"] if payments else "pix",
        status=status,
    )
    db.add(sale)
    db.flush()

    for it in items:
        db.add(
            SaleItem(
                sale_id=sale.id,
                item_type=it["item_type"],
                item_id=it["item_id"],
                name=it["name"],
                quantity=it.get("quantity", 1.0),
                unit_price=it["unit_price"],
                subtotal=it["subtotal"],
                status=it.get("status", "active"),
            )
        )

    for pay in payments:
        db.add(
            SalePayment(
                sale_id=sale.id,
                payment_method=pay["payment_method"],
                amount=pay["amount"],
            )
        )

    db.commit()
    db.refresh(sale)
    return sale


def test_addon_catalog_is_zero_price_and_opt_in_syncs_feature_flag(db: Session, tenant_id: int):
    service = FiscalService()
    catalog = service.get_addon_catalog()
    assert len(catalog) == 1
    assert catalog[0].id == "nfce_starter"
    assert catalog[0].price_cents == 0
    assert catalog[0].is_free_tier is True

    # Antes de ativar, status é inativo
    status_before = service.get_addon_status(db, tenant_id)
    assert status_before.addon_status == "inactive"

    # Ativar pacote gratuito
    status_after = service.activate_addon(db, tenant_id, package_id="nfce_starter")
    assert status_after.addon_status == "active"
    assert status_after.addon_price_cents == 0

    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).one()
    assert tenant.feature_flags.get("fiscal_nfce") is True

    # Desativar pacote desliga flag e emissão
    status_off = service.deactivate_addon(db, tenant_id)
    assert status_off.addon_status == "inactive"
    db.refresh(tenant)
    assert tenant.feature_flags.get("fiscal_nfce") is False


def test_config_encrypts_and_masks_csc_token(db: Session, tenant_id: int):
    service = FiscalService()
    service.activate_addon(db, tenant_id)

    resp = service.update_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(
            is_enabled=True,
            cnpj="11.222.333/0001-81",
            razao_social="PETSHOP SEGURANCA LTDA",
            inscricao_estadual="110042490114",
            codigo_municipio_ibge="3550308",
            csc_id="000001",
            csc_token="SUPER-SECRET-TOKEN-9999",
        ),
    )

    assert resp.has_csc_token is True
    assert resp.csc_token_masked is not None
    assert resp.csc_token_masked.endswith("9999")
    assert "SUPER-SECRET" not in resp.csc_token_masked

    raw_row = db.query(TenantFiscalConfig).filter(TenantFiscalConfig.tenant_id == tenant_id).one()
    assert raw_row.csc_token_encrypted is not None
    assert "SUPER-SECRET" not in raw_row.csc_token_encrypted
    assert decrypt_secret(raw_row.csc_token_encrypted) == "SUPER-SECRET-TOKEN-9999"


def test_certificate_upload_validates_password_and_expiration(db: Session, tenant_id: int):
    service = FiscalService()
    service.activate_addon(db, tenant_id)

    valid_pfx = _generate_test_pfx(password="senha-cert-123", days_valid=180)

    # Senha errada deve falhar na pré-validação
    with pytest.raises(FiscalValidationError) as exc_info:
        service.upload_certificate(db, tenant_id, pfx_bytes=valid_pfx, password="wrong")
    assert exc_info.value.error_code == "INVALID_CERTIFICATE_PASSWORD"

    # Certificado vencido deve falhar na pré-validação
    expired_pfx = _generate_test_pfx(password="senha-cert-123", days_valid=-5)
    with pytest.raises(FiscalValidationError) as exc_exp:
        service.upload_certificate(db, tenant_id, pfx_bytes=expired_pfx, password="senha-cert-123")
    assert exc_exp.value.error_code == "CERTIFICATE_EXPIRED"

    # Certificado válido extrai metadados e não salva binário no banco
    upload_res = service.upload_certificate(
        db, tenant_id, pfx_bytes=valid_pfx, password="senha-cert-123"
    )
    assert "PETSHOP PILOTO LTDA" in upload_res.certificate_subject
    assert upload_res.certificate_days_remaining >= 179
    assert upload_res.synced_with_provider is True


def test_emit_nfce_happy_path_and_idempotency(db: Session, tenant_id: int):
    _setup_ready_fiscal_config(db, tenant_id)
    prod = _create_product(db, tenant_id, name="Ração Premium 10kg", price=120.0, ncm="23091000")
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": prod.id,
                "name": prod.name,
                "quantity": 2.0,
                "unit_price": 120.0,
                "subtotal": 240.0,
            }
        ],
        payments=[{"payment_method": "pix", "amount": 240.0}],
        total_amount=240.0,
    )

    service = FiscalService()
    doc = service.emit_nfce_for_sale(db, tenant_id, sale.id)

    assert doc.status == "authorized"
    assert doc.numero == 1
    assert doc.serie == 1
    assert doc.chave_acesso is not None and len(doc.chave_acesso) == 44
    assert doc.protocolo is not None
    assert doc.total_products_amount == 240.0
    assert doc.can_cancel is True
    assert doc.can_retry is False
    assert doc.danfe_url == f"/api/v1/fiscal/documents/{doc.id}/danfe"

    # Verifica serialização com fuso horário de Brasília (-03:00)
    serialized = doc.model_dump(mode="json")
    assert str(serialized["authorized_at"]).endswith("-03:00")
    assert str(serialized["created_at"]).endswith("-03:00")

    # Verifica incremento automático da numeração
    cfg = db.query(TenantFiscalConfig).filter(TenantFiscalConfig.tenant_id == tenant_id).one()
    assert cfg.nfce_next_number == 2

    # Idempotência: segunda chamada retorna o mesmo documento sem duplicar
    doc_second = service.emit_nfce_for_sale(db, tenant_id, sale.id)
    assert doc_second.id == doc.id
    assert db.query(FiscalDocument).filter(FiscalDocument.sale_id == sale.id).count() == 1

    # Renderização do DANFE térmico 80mm no Mock
    raw_doc = db.query(FiscalDocument).filter(FiscalDocument.id == doc.id).one()
    danfe_html = render_mock_danfe_html(raw_doc, cfg)
    assert "DANFE NFC-e" in danfe_html
    assert "Ração Premium 10kg" in danfe_html
    assert "SEM VALOR FISCAL" in danfe_html


def test_mixed_sale_allocates_only_products_with_exact_decimal_math(db: Session, tenant_id: int):
    _setup_ready_fiscal_config(db, tenant_id)
    p1 = _create_product(db, tenant_id, name="Ração 3kg", price=60.0, ncm="23091000")
    p2 = _create_product(db, tenant_id, name="Petisco Natural", price=40.0, ncm="23091000")

    # Venda mista: R$ 100 em serviços (Banho) + R$ 100 em produtos, com R$ 20 de desconto (10%)
    # Total pago = R$ 180 (R$ 100 cartão + R$ 80 pix)
    # Fatia dos produtos = R$ 100 bruto - R$ 10 desconto = R$ 90 líquido!
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "service",
                "item_id": 999,
                "name": "Banho & Tosa",
                "quantity": 1.0,
                "unit_price": 100.0,
                "subtotal": 100.0,
            },
            {
                "item_type": "product",
                "item_id": p1.id,
                "name": p1.name,
                "quantity": 1.0,
                "unit_price": 60.0,
                "subtotal": 60.0,
            },
            {
                "item_type": "product",
                "item_id": p2.id,
                "name": p2.name,
                "quantity": 1.0,
                "unit_price": 40.0,
                "subtotal": 40.0,
            },
        ],
        payments=[
            {"payment_method": "credit_card", "amount": 100.0},
            {"payment_method": "pix", "amount": 80.0},
        ],
        discount_amount=20.0,
        total_amount=180.0,
    )

    service = FiscalService()
    doc = service.emit_nfce_for_sale(db, tenant_id, sale.id)

    assert doc.status == "authorized"
    assert doc.discount_amount == 10.0
    assert doc.total_products_amount == 90.0

    raw_doc = db.query(FiscalDocument).filter(FiscalDocument.id == doc.id).one()
    req_items = raw_doc.raw_request_payload["items"]
    req_payments = raw_doc.raw_request_payload["payments"]
    assert len(req_items) == 2
    assert sum(Decimal(str(p["amount"])) for p in req_payments) == Decimal("90.00")


def test_preflight_validation_blocks_service_only_and_missing_ncm_without_sentry_spam(
    db: Session, tenant_id: int
):
    _setup_ready_fiscal_config(db, tenant_id)
    service = FiscalService()

    # 1. Venda só de serviços
    service_only_sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "service",
                "item_id": 10,
                "name": "Tosa Higiênica",
                "quantity": 1.0,
                "unit_price": 70.0,
                "subtotal": 70.0,
            }
        ],
        payments=[{"payment_method": "pix", "amount": 70.0}],
        total_amount=70.0,
    )

    with patch("app.modules.fiscal.telemetry.sentry_sdk.capture_exception") as mock_sentry_exc:
        with pytest.raises(FiscalValidationError) as exc_info:
            service.emit_nfce_for_sale(db, tenant_id, service_only_sale.id)
        assert exc_info.value.error_code == "NO_PRODUCT_ITEMS"
        mock_sentry_exc.assert_not_called()

    # 2. Produto sem NCM válido
    bad_prod = _create_product(db, tenant_id, name="Coleira Sem NCM", price=35.0, ncm=None)
    bad_sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": bad_prod.id,
                "name": bad_prod.name,
                "quantity": 1.0,
                "unit_price": 35.0,
                "subtotal": 35.0,
            }
        ],
        payments=[{"payment_method": "money", "amount": 35.0}],
        total_amount=35.0,
    )

    with pytest.raises(FiscalValidationError) as exc_ncm:
        service.emit_nfce_for_sale(db, tenant_id, bad_sale.id)
    assert exc_ncm.value.error_code == "INVALID_PRODUCT_NCM"


def test_sefaz_rejection_logs_warning_to_sentry_and_allows_retry_after_fix(
    db: Session, tenant_id: int
):
    _setup_ready_fiscal_config(db, tenant_id)
    prod = _create_product(db, tenant_id, name="Ração Teste", price=80.0, ncm="00000000")
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "unit_price": 80.0,
                "subtotal": 80.0,
            }
        ],
        payments=[{"payment_method": "pix", "amount": 80.0}],
        total_amount=80.0,
    )

    service = FiscalService()
    with patch("app.modules.fiscal.telemetry.sentry_sdk.capture_message") as mock_sentry_msg:
        doc_rej = service.emit_nfce_for_sale(db, tenant_id, sale.id)
        assert doc_rej.status == "rejected"
        assert doc_rej.sefaz_status_code == "778"
        assert doc_rej.can_retry is True
        mock_sentry_msg.assert_called_once()
        assert mock_sentry_msg.call_args.kwargs.get("level") == "warning"

    # Corrige o NCM do produto e faz retry -> deve emitir novo ref e autorizar!
    prod.ncm = "23091000"
    db.commit()

    doc_ok = service.retry_document(db, tenant_id, doc_rej.id)
    assert doc_ok.status == "authorized"
    assert doc_ok.id != doc_rej.id


def test_timeout_fallback_schedules_retry_reports_sentry_and_reconciles(
    db: Session, tenant_id: int
):
    _setup_ready_fiscal_config(db, tenant_id)
    prod = _create_product(db, tenant_id, name="Shampoo Pet", price=45.0, ncm="33051000")
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "unit_price": 45.0,
                "subtotal": 45.0,
            }
        ],
        payments=[{"payment_method": "debit_card", "amount": 45.0}],
        total_amount=45.0,
    )

    service = FiscalService()
    with patch("app.modules.fiscal.telemetry.sentry_sdk.capture_exception") as mock_sentry_exc:
        # CPF gatilho 00000000002 dispara FiscalTimeoutError no MockFiscalProvider
        doc_err = service.emit_nfce_for_sale(db, tenant_id, sale.id, customer_cpf="00000000002")
        assert doc_err.status == "error"
        assert doc_err.error_code == "FISCAL_PROVIDER_TIMEOUT"
        assert doc_err.next_retry_at is not None
        assert doc_err.can_retry is True
        mock_sentry_exc.assert_called_once()

    # Força next_retry_at para o passado e executa o cron de reconciliação
    raw = db.query(FiscalDocument).filter(FiscalDocument.id == doc_err.id).one()
    raw.next_retry_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    db.commit()

    summary = service.reconcile_pending_documents(db)
    assert summary.checked >= 1
    assert summary.authorized >= 1

    db.refresh(raw)
    assert raw.status == "authorized"
    assert raw.chave_acesso is not None


def test_cancel_nfce_validates_reason_and_window_then_cancels(db: Session, tenant_id: int):
    _setup_ready_fiscal_config(db, tenant_id)
    prod = _create_product(db, tenant_id, name="Brinquedo Mordedor", price=29.90, ncm="39269090")
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "unit_price": 29.90,
                "subtotal": 29.90,
            }
        ],
        payments=[{"payment_method": "money", "amount": 29.90}],
        total_amount=29.90,
    )

    service = FiscalService()
    doc = service.emit_nfce_for_sale(db, tenant_id, sale.id)

    # Justificativa curta (< 15 chars) rejeitada
    with pytest.raises(FiscalValidationError) as exc_short:
        service.cancel_document(db, tenant_id, doc.id, reason="erro")
    assert exc_short.value.error_code == "CANCEL_REASON_TOO_SHORT"

    # Fora da janela de 30 min rejeitada
    raw = db.query(FiscalDocument).filter(FiscalDocument.id == doc.id).one()
    raw.authorized_at = datetime.now(timezone.utc) - timedelta(minutes=35)
    db.commit()

    with pytest.raises(FiscalValidationError) as exc_win:
        service.cancel_document(
            db, tenant_id, doc.id, reason="Cliente desistiu da compra no balcao"
        )
    assert exc_win.value.error_code == "CANCEL_WINDOW_EXCEEDED"

    # Dentro da janela de 30 min cancela com sucesso
    raw.authorized_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()

    cancelled = service.cancel_document(
        db, tenant_id, doc.id, reason="Cliente desistiu da compra no balcao"
    )
    assert cancelled.status == "cancelled"
    assert cancelled.sefaz_status_code == "135"
    assert cancelled.cancelled_at is not None

    events = db.query(FiscalEventLog).filter(FiscalEventLog.fiscal_document_id == doc.id).all()
    event_types = {e.event_type for e in events}
    assert "cancelled" in event_types


def test_focus_webhook_validates_secret_and_updates_status_idempotently(
    db: Session, tenant_id: int, monkeypatch
):
    _setup_ready_fiscal_config(db, tenant_id)
    prod = _create_product(db, tenant_id)
    sale = _create_sale(
        db,
        tenant_id,
        items=[
            {
                "item_type": "product",
                "item_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "unit_price": 150.0,
                "subtotal": 150.0,
            }
        ],
        payments=[{"payment_method": "pix", "amount": 150.0}],
        total_amount=150.0,
    )

    pending_doc = FiscalDocument(
        tenant_id=tenant_id,
        sale_id=sale.id,
        ref=f"dp-t{tenant_id}-s{sale.id}-webhook",
        model="65",
        environment="homologacao",
        provider="focus_nfe",
        status="processing",
        total_products_amount=150.0,
        discount_amount=0.0,
    )
    db.add(pending_doc)
    db.commit()

    monkeypatch.setattr(settings, "FOCUS_NFE_WEBHOOK_SECRET", "top-secret-hook")
    service = FiscalService()

    # Segredo inválido -> FiscalAuthError
    with pytest.raises(FiscalAuthError):
        service.handle_focus_webhook(
            db,
            {"ref": pending_doc.ref, "status": "autorizado"},
            provided_secret="wrong",
        )

    # Segredo válido -> atualiza para autorizado
    res = service.handle_focus_webhook(
        db,
        {
            "ref": pending_doc.ref,
            "status": "autorizado",
            "status_sefaz": "100",
            "mensagem_sefaz": "Autorizado o uso da NF-e",
            "chave_nfe": "NFe35261211222333000181650010000000421000000421",
            "numero": 42,
            "serie": 1,
            "protocolo": "135260000000042",
            "caminho_danfe": "https://homologacao.focusnfe.com.br/danfe/42.pdf",
        },
        provided_secret="top-secret-hook",
    )
    assert res["status"] == "processed"
    assert res["document_status"] == "authorized"

    db.refresh(pending_doc)
    assert pending_doc.numero == 42
    assert pending_doc.chave_acesso == "35261211222333000181650010000000421000000421"

    # Listagem filtrada por data no fuso de Brasília
    today_br = get_brazil_today()
    items, total = service.list_documents(
        db, tenant_id, start_date=today_br, end_date=today_br
    )
    assert total >= 1
    assert any(item.id == pending_doc.id for item in items)


def test_direct_focus_sandbox_token_mode_works_without_reseller_token(
    db: Session, tenant_id: int, monkeypatch
):
    monkeypatch.setattr(settings, "FOCUS_NFE_RESELLER_TOKEN", "")
    service = FiscalService()
    service.activate_addon(db, tenant_id)

    cfg = service.update_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(
            is_enabled=True,
            environment="homologacao",
            provider_override="focus_nfe",
            cnpj="11222333000181",
            razao_social="PETSHOP PILOTO SANDBOX LTDA",
            inscricao_estadual="110042490114",
            codigo_municipio_ibge="3550308",
            focus_token_homologacao="focus_free_sandbox_token_1234",
        ),
    )

    assert cfg.effective_provider == "focus_nfe"
    assert cfg.has_focus_token_homologacao is True
    assert cfg.focus_token_homologacao_masked is not None
    assert cfg.focus_token_homologacao_masked.endswith("1234")
    assert cfg.is_ready_to_emit is True


def test_update_config_sync_now_updates_tenant_address_and_allows_omitted_ibge(db, tenant_id):
    """
    Garante que o fluxo simplificado:
    1) Persiste endereço diretamente no Tenant e retorna no GET /fiscal/config;
    2) Sincroniza com sync_now=True mesmo antes de ativar o switch do PDV;
    3) Não exige que o dono do petshop digite o código IBGE manualmente.
    """
    service = FiscalService(provider=MockFiscalProvider())
    service.activate_addon(db, tenant_id)

    cfg = service.update_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(
            is_enabled=False,
            sync_now=True,
            cnpj="11.222.333/0001-81",
            razao_social="PETSHOP SIMPLIFICADO LTDA",
            inscricao_estadual="110042490114",
            regime_tributario=1,
            cep="01001-000",
            street="Praça da Sé",
            number="100",
            complement="Loja 1",
            neighborhood="Sé",
            city="São Paulo",
            state="sp",
        ),
    )

    assert cfg.focus_company_synced is True
    assert cfg.cep == "01001000"
    assert cfg.street == "Praça da Sé"
    assert cfg.number == "100"
    assert cfg.complement == "Loja 1"
    assert cfg.city == "São Paulo"
    assert cfg.state == "SP"

    # Ativando no PDV sem informar IBGE manual deve ficar pronto para emitir no mock
    cfg_enabled = service.update_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(is_enabled=True),
    )
    assert cfg_enabled.is_ready_to_emit is True

    reloaded = service.get_config(db, tenant_id)
    assert reloaded.street == "Praça da Sé"
    assert reloaded.cep == "01001000"


def test_setup_and_sync_blocks_incomplete_data_before_calling_provider(db, tenant_id):
    """
    Garante que o fluxo atômico POST /fiscal/config/sync NÃO cria empresa pela metade
    na Focus NFe quando faltar IE, endereço, CSC ou Certificado A1 válido, e quando tudo
    estiver completo sincroniza empresa + certificado e já ativa automaticamente no PDV.
    """
    calls: list[str] = []

    class FakeFocusProvider(MockFiscalProvider):
        provider_name = "focus_nfe"

        def sync_company(self, config, *, csc_token, tenant_address):
            calls.append("sync_company")
            return super().sync_company(config, csc_token=csc_token, tenant_address=tenant_address)

        def upload_certificate(self, config, *, pfx_bytes, password):
            calls.append("upload_certificate")
            return super().upload_certificate(config, pfx_bytes=pfx_bytes, password=password)

    service = FiscalService(provider=FakeFocusProvider())
    service.activate_addon(db, tenant_id)

    base_payload = dict(
        cnpj="11.222.333/0001-81",
        razao_social="PETSHOP COMPLETO LTDA",
        inscricao_estadual="110042490114",
        regime_tributario=1,
        cep="01001-000",
        street="Praça da Sé",
        number="100",
        neighborhood="Sé",
        city="São Paulo",
        state="SP",
        csc_id="000001",
        csc_token="CSC-REAL-9999",
    )
    valid_pfx = _generate_test_pfx(password="cert-ok-123", days_valid=365)

    # 1. Sem IE -> bloqueia ANTES de chamar provider
    with pytest.raises(FiscalValidationError) as exc_ie:
        service.setup_and_sync_config(
            db,
            tenant_id,
            TenantFiscalConfigUpdate(**{**base_payload, "inscricao_estadual": ""}),
            pfx_bytes=valid_pfx,
            cert_password="cert-ok-123",
        )
    assert exc_ie.value.error_code == "MISSING_IE"
    assert calls == []

    # 2. Sem CSC -> bloqueia ANTES de chamar provider
    with pytest.raises(FiscalValidationError) as exc_csc:
        service.setup_and_sync_config(
            db,
            tenant_id,
            TenantFiscalConfigUpdate(**{**base_payload, "csc_id": "", "csc_token": ""}),
            pfx_bytes=valid_pfx,
            cert_password="cert-ok-123",
        )
    assert exc_csc.value.error_code == "MISSING_CSC"
    assert calls == []

    # 3. Sem Certificado A1 -> bloqueia ANTES de chamar provider
    with pytest.raises(FiscalValidationError) as exc_cert:
        service.setup_and_sync_config(
            db,
            tenant_id,
            TenantFiscalConfigUpdate(**base_payload),
        )
    assert exc_cert.value.error_code == "MISSING_CERTIFICATE"
    assert calls == []

    # 4. Certificado com senha errada -> bloqueia LOCALMENTE sem criar empresa na Focus
    with pytest.raises(FiscalValidationError) as exc_pwd:
        service.setup_and_sync_config(
            db,
            tenant_id,
            TenantFiscalConfigUpdate(**base_payload),
            pfx_bytes=valid_pfx,
            cert_password="senha-errada",
        )
    assert exc_pwd.value.error_code == "INVALID_CERTIFICATE_PASSWORD"
    assert calls == []

    # 5. Tudo completo e válido -> sincroniza empresa + sobe .pfx + ativa automaticamente no PDV
    res = service.setup_and_sync_config(
        db,
        tenant_id,
        TenantFiscalConfigUpdate(**base_payload),
        pfx_bytes=valid_pfx,
        cert_password="cert-ok-123",
    )
    assert calls == ["sync_company", "upload_certificate"]
    assert res.focus_company_synced is True
    assert res.has_certificate is True
    assert res.is_enabled is True
    assert res.is_ready_to_emit is True


def test_fiscal_environment_env_var_controls_homologacao_and_producao(db, tenant_id, monkeypatch):
    """
    Garante que settings.FISCAL_ENVIRONMENT é a fonte única de verdade:
    - Em QA/local (FISCAL_ENVIRONMENT=homologacao), sobrescreve até mesmo um banco
      cujo registro tenha environment='producao' (ex: restore de backup);
    - Em produção (FISCAL_ENVIRONMENT=producao), usa 'producao' automaticamente.
    """
    service = FiscalService(provider=MockFiscalProvider())
    service.activate_addon(db, tenant_id)

    # Simula registro vindo de produção restaurado em ambiente QA/homologação
    row = db.query(TenantFiscalConfig).filter(TenantFiscalConfig.tenant_id == tenant_id).one()
    row.environment = "producao"
    db.flush()

    monkeypatch.setattr(settings, "FISCAL_ENVIRONMENT", "homologacao")
    cfg_qa = service.get_config(db, tenant_id)
    assert cfg_qa.environment == "homologacao"

    # Alternando a chave do servidor para produção
    monkeypatch.setattr(settings, "FISCAL_ENVIRONMENT", "producao")
    cfg_prod = service.get_config(db, tenant_id)
    assert cfg_prod.environment == "producao"

