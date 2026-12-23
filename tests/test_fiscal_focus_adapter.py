from decimal import Decimal
import json

import httpx
import pytest

from app.config.settings import settings
from app.modules.fiscal.exceptions import (
    FiscalAuthError,
    FiscalProviderUnavailableError,
    FiscalSefazRejectionError,
    FiscalTimeoutError,
)
from app.modules.fiscal.models import TenantFiscalConfig
from app.modules.fiscal.providers.focus_nfe import FocusNFeProvider
from app.modules.fiscal.telemetry import sanitize_fiscal_payload
from app.modules.fiscal.validator import (
    PreparedFiscalItem,
    PreparedFiscalPayment,
    PreparedNfcePayload,
)


def _sample_config() -> TenantFiscalConfig:
    return TenantFiscalConfig(
        tenant_id=1,
        addon_status="active",
        is_enabled=True,
        environment="homologacao",
        cnpj="11222333000181",
        razao_social="PETSHOP TESTE LTDA",
        nome_fantasia="Petshop Teste",
        inscricao_estadual="110042490114",
        regime_tributario=1,
        codigo_municipio_ibge="3550308",
        csc_id="000001",
        nfce_serie=1,
        nfce_next_number=10,
    )


def _sample_payload() -> PreparedNfcePayload:
    return PreparedNfcePayload(
        items=[
            PreparedFiscalItem(
                item_number=1,
                product_id=101,
                code="RACAO-15",
                description="Ração Golden 15kg",
                ncm="23091000",
                cfop="5405",
                csosn="500",
                cest=None,
                origem="0",
                unit="UN",
                quantity=Decimal("1"),
                unit_price=Decimal("150.00"),
                gross_subtotal=Decimal("150.00"),
                discount_amount=Decimal("0.00"),
                net_subtotal=Decimal("150.00"),
                barcode="7891234567890",
            )
        ],
        payments=[
            PreparedFiscalPayment(
                sefaz_code="17",
                original_method="pix",
                amount=Decimal("150.00"),
            )
        ],
        gross_products_total=Decimal("150.00"),
        products_discount=Decimal("0.00"),
        net_products_total=Decimal("150.00"),
        customer_cpf=None,
    )


def test_focus_provider_emit_nfce_success_and_payload_format():
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "autorizado",
                "status_sefaz": "100",
                "mensagem_sefaz": "Autorizado o uso da NF-e",
                "chave_nfe": "NFe35261211222333000181650010000000101000000105",
                "numero": 10,
                "serie": 1,
                "protocolo": "135260000000010",
                "caminho_danfe": "/arquivos/danfe-10.pdf",
                "caminho_xml_nota_fiscal": "/arquivos/nfe-10.xml",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    res = provider.emit_nfce(
        ref="dp-t1-s50-a1",
        config=_sample_config(),
        payload=_sample_payload(),
        company_token="focus_company_tok_123",
    )

    assert res.status == "authorized"
    assert res.numero == 10
    assert res.chave_acesso == "35261211222333000181650010000000101000000105"
    assert res.danfe_url == "https://homologacao.focusnfe.com.br/arquivos/danfe-10.pdf"

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert str(req.url) == "https://homologacao.focusnfe.com.br/v2/nfce?ref=dp-t1-s50-a1"
    body = json.loads(req.content.decode("utf-8"))
    assert body["data_emissao"].endswith("-03:00")
    assert body["presenca_comprador"] == 1
    assert body["items"][0]["codigo_ncm"] == "23091000"
    assert body["formas_pagamento"][0] == {"forma_pagamento": "17", "valor_pagamento": 150.0}


def test_focus_provider_timeout_recovers_via_idempotent_get():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            raise httpx.ReadTimeout("Simulated read timeout on POST")
        return httpx.Response(
            200,
            json={
                "status": "autorizado",
                "status_sefaz": "100",
                "chave_nfe": "NFe35261211222333000181650010000000111000000116",
                "numero": 11,
                "serie": 1,
                "protocolo": "135260000000011",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    res = provider.emit_nfce(
        ref="dp-t1-s51-a1",
        config=_sample_config(),
        payload=_sample_payload(),
        company_token="focus_company_tok_123",
    )

    assert calls == ["POST /v2/nfce", "GET /v2/nfce/dp-t1-s51-a1"]
    assert res.status == "authorized"
    assert res.numero == 11


def test_focus_provider_timeout_raises_when_recovery_also_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("SEFAZ completely down")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    with pytest.raises(FiscalTimeoutError):
        provider.emit_nfce(
            ref="dp-t1-s52-a1",
            config=_sample_config(),
            payload=_sample_payload(),
            company_token="focus_company_tok_123",
        )


def test_focus_provider_maps_503_401_and_422_correctly():
    # 503 -> FiscalProviderUnavailableError
    client_503 = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, json={"mensagem": "down"}))
    )
    with pytest.raises(FiscalProviderUnavailableError):
        FocusNFeProvider(http_client=client_503).emit_nfce(
            ref="r503", config=_sample_config(), payload=_sample_payload(), company_token="tok"
        )

    # 401 -> FiscalAuthError
    client_401 = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(401, json={"mensagem": "invalid"}))
    )
    with pytest.raises(FiscalAuthError):
        FocusNFeProvider(http_client=client_401).emit_nfce(
            ref="r401", config=_sample_config(), payload=_sample_payload(), company_token="tok"
        )

    # 422 -> FiscalSefazRejectionError com mensagem traduzida
    client_422 = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                422,
                json={"status_sefaz": "778", "mensagem_sefaz": "Informado NCM inexistente"},
            )
        )
    )
    with pytest.raises(FiscalSefazRejectionError) as exc_422:
        FocusNFeProvider(http_client=client_422).emit_nfce(
            ref="r422", config=_sample_config(), payload=_sample_payload(), company_token="tok"
        )
    assert exc_422.value.sefaz_status_code == "778"
    assert "NCM inexistente" in exc_422.value.message


def test_focus_provider_sync_company_and_cancel(monkeypatch):
    monkeypatch.setattr(settings, "FOCUS_NFE_RESELLER_TOKEN", "reseller_master_tok")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/empresas":
            return httpx.Response(
                200,
                json={
                    "id": "emp_987",
                    "token_homologacao": "tok_hom_987",
                    "token_producao": "tok_prod_987",
                },
            )
        if request.method == "DELETE" and request.url.path == "/v2/nfce/dp-t1-s55-a1":
            return httpx.Response(
                200,
                json={
                    "status": "cancelado",
                    "status_sefaz": "135",
                    "mensagem_sefaz": "Evento registrado",
                    "caminho_xml_cancelamento": "/arquivos/cancel-55.xml",
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    sync = provider.sync_company(
        _sample_config(),
        csc_token="CSC-RAW-123",
        tenant_address={"street": "Rua A", "number": "10", "city": "São Paulo", "state": "SP", "cep": "01001000"},
    )
    assert sync.external_company_id == "emp_987"
    assert sync.token_homologacao == "tok_hom_987"

    cancel = provider.cancel_nfce(
        ref="dp-t1-s55-a1",
        reason="Cancelamento de teste com mais de 15 caracteres",
        config=_sample_config(),
        company_token="tok_hom_987",
    )
    assert cancel.status == "cancelled"
    assert cancel.cancel_xml_url == "https://homologacao.focusnfe.com.br/arquivos/cancel-55.xml"


def test_telemetry_sanitizes_all_sensitive_fiscal_fields():
    raw = {
        "cnpj": "11222333000181",
        "csc_token": "SECRET_CSC",
        "senha_certificado": "123456",
        "arquivo_certificado_base64": "MIIK...",
        "nested": {"token_producao": "TOK_PROD", "safe_field": "ok"},
    }
    clean = sanitize_fiscal_payload(raw)
    assert clean["cnpj"] == "11222333000181"
    assert clean["csc_token"] == "[REDACTED]"
    assert clean["senha_certificado"] == "[REDACTED]"
    assert clean["arquivo_certificado_base64"] == "[REDACTED]"
    assert clean["nested"]["token_producao"] == "[REDACTED]"
    assert clean["nested"]["safe_field"] == "ok"


def test_focus_provider_sync_company_reuses_existing_on_422(monkeypatch):
    monkeypatch.setattr(settings, "FOCUS_NFE_RESELLER_TOKEN", "reseller_master_tok")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path == "/v2/empresas":
            return httpx.Response(422, json={"codigo": "erro_validacao", "mensagem": "CNPJ já cadastrado"})
        if request.method == "GET" and request.url.path == "/v2/empresas":
            return httpx.Response(200, json=[{"id": 555, "cnpj": "11222333000181"}])
        if request.method == "PUT" and request.url.path == "/v2/empresas/555":
            return httpx.Response(
                200,
                json={
                    "id": 555,
                    "token_homologacao": "tok_hom_555",
                    "token_producao": "tok_prod_555",
                    "codigo_municipio": "3550308",
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    cfg = _sample_config()
    cfg.focus_company_id = None
    sync = provider.sync_company(
        cfg,
        csc_token="CSC-RAW-123",
        tenant_address={
            "street": "Rua A",
            "number": "10",
            "complement": "Sala 2",
            "city": "São Paulo",
            "state": "SP",
            "cep": "01001000",
        },
    )
    assert sync.external_company_id == "555"
    assert sync.token_homologacao == "tok_hom_555"
    assert any(m == "PUT" and "/v2/empresas/555" in u for m, u in calls)


def test_focus_provider_sync_company_recreates_when_deleted_externally_404(monkeypatch):
    monkeypatch.setattr(settings, "FOCUS_NFE_RESELLER_TOKEN", "reseller_master_tok")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "PUT" and request.url.path == "/v2/empresas/old_id":
            return httpx.Response(404, json={"codigo": "nao_encontrado", "mensagem": "Empresa não encontrada"})
        if request.method == "POST" and request.url.path == "/v2/empresas":
            return httpx.Response(
                201,
                json={
                    "id": 777,
                    "token_homologacao": "tok_hom_777",
                    "token_producao": "tok_prod_777",
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = FocusNFeProvider(http_client=client)

    cfg = _sample_config()
    cfg.focus_company_id = "old_id"
    sync = provider.sync_company(
        cfg,
        csc_token="CSC-RAW-123",
        tenant_address={"street": "Rua A", "number": "10", "city": "São Paulo", "state": "SP", "cep": "01001000"},
    )
    assert sync.external_company_id == "777"
    assert sync.token_homologacao == "tok_hom_777"
    assert calls[0][0] == "PUT"
    assert calls[1][0] == "POST"
