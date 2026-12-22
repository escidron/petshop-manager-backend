from datetime import datetime, timezone
import hashlib
import html
from typing import Any

from app.modules.fiscal.exceptions import (
    FiscalSefazRejectionError,
    FiscalTimeoutError,
)
from app.modules.fiscal.models import FiscalDocument, TenantFiscalConfig
from app.modules.fiscal.providers.base import (
    CancellationResult,
    CompanySyncResult,
    EmissionResult,
    FiscalProvider,
)
from app.modules.fiscal.validator import PreparedNfcePayload, only_digits, translate_sefaz_message
from app.utils.timezone import get_brazil_now, to_brazil_datetime


def _compute_mod11_dv(key43: str) -> str:
    weight = 2
    total = 0
    for ch in reversed(key43):
        total += int(ch) * weight
        weight = 2 if weight == 9 else weight + 1
    remainder = total % 11
    dv = 0 if remainder in (0, 1) else 11 - remainder
    return str(dv)


def generate_mock_access_key(
    *,
    ibge_code: str | None,
    cnpj: str | None,
    serie: int,
    numero: int,
    ref: str,
) -> str:
    uf_code = (only_digits(ibge_code) or "35")[:2].zfill(2)
    now_br = get_brazil_now()
    aamm = now_br.strftime("%y%m")
    cnpj_digits = (only_digits(cnpj) or "00000000000191").zfill(14)[:14]
    modelo = "65"
    serie_str = str(serie).zfill(3)[-3:]
    numero_str = str(numero).zfill(9)[-9:]
    tp_emis = "1"
    cnf = str(int(hashlib.sha256(ref.encode("utf-8")).hexdigest()[:8], 16) % 100_000_000).zfill(8)
    key43 = f"{uf_code}{aamm}{cnpj_digits}{modelo}{serie_str}{numero_str}{tp_emis}{cnf}"
    return f"{key43}{_compute_mod11_dv(key43)}"


def render_mock_danfe_html(doc: FiscalDocument, config: TenantFiscalConfig | None) -> str:
    """Renderiza um cupom térmico HTML 80mm fiel ao DANFE NFC-e para validação no PDV."""
    razao = html.escape((config.razao_social if config and config.razao_social else "PETSHOP DEMONSTRAÇÃO LTDA"))
    cnpj_raw = only_digits(config.cnpj if config else None) or "00000000000191"
    cnpj_fmt = f"{cnpj_raw[:2]}.{cnpj_raw[2:5]}.{cnpj_raw[5:8]}/{cnpj_raw[8:12]}-{cnpj_raw[12:14]}"
    ie = html.escape(config.inscricao_estadual if config and config.inscricao_estadual else "ISENTO")

    chave = doc.chave_acesso or ("0" * 44)
    chave_grouped = " ".join(chave[i : i + 4] for i in range(0, len(chave), 4))
    req = doc.raw_request_payload or {}
    items = req.get("items") or []
    payments = req.get("payments") or []

    rows_html = ""
    for item in items:
        desc = html.escape(str(item.get("description", "Produto")))
        qty = item.get("quantity", 1)
        unit = html.escape(str(item.get("unit", "UN")))
        unit_price = float(item.get("unit_price", 0))
        net = float(item.get("net_subtotal", 0))
        ncm = html.escape(str(item.get("ncm", "")))
        rows_html += (
            f"<tr>"
            f"<td>{desc}<br/><small>NCM {ncm} · {qty} {unit} x R$ {unit_price:.2f}</small></td>"
            f"<td style='text-align:right;white-space:nowrap'>R$ {net:.2f}</td>"
            f"</tr>"
        )

    pay_html = ""
    pay_labels = {
        "money": "Dinheiro",
        "credit_card": "Cartão de Crédito",
        "debit_card": "Cartão de Débito",
        "pix": "PIX",
        "other": "Outros",
        "package": "Pacote",
    }
    for pay in payments:
        label = pay_labels.get(str(pay.get("original_method", "other")), "Outros")
        amt = float(pay.get("amount", 0))
        pay_html += f"<div class='row'><span>{label}</span><span>R$ {amt:.2f}</span></div>"

    auth_br = to_brazil_datetime(doc.authorized_at) if doc.authorized_at else get_brazil_now()
    auth_str = auth_br.strftime("%d/%m/%Y %H:%M:%S")
    cpf_line = f"CPF/CNPJ Consumidor: {html.escape(doc.customer_cpf)}" if doc.customer_cpf else "CONSUMIDOR NÃO IDENTIFICADO"
    status_banner = (
        "<div class='banner canceled'>CUPOM FISCAL CANCELADO</div>"
        if doc.status == "cancelled"
        else "<div class='banner'>AMBIENTE DE SIMULAÇÃO (MOCK) — SEM VALOR FISCAL</div>"
    )

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8" />
  <title>DANFE NFC-e #{doc.numero or doc.id}</title>
  <style>
    @page {{ size: 80mm auto; margin: 4mm; }}
    body {{ font-family: 'Courier New', monospace; font-size: 11px; color: #111; width: 72mm; margin: 0 auto; padding: 8px; }}
    .center {{ text-align: center; }}
    .bold {{ font-weight: bold; }}
    .divider {{ border-top: 1px dashed #333; margin: 6px 0; }}
    .banner {{ background: #fef3c7; border: 1px solid #d97706; color: #92400e; padding: 4px; text-align: center; font-weight: bold; font-size: 10px; margin: 6px 0; }}
    .banner.canceled {{ background: #fee2e2; border-color: #dc2626; color: #991b1b; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 10px; }}
    td {{ padding: 2px 0; vertical-align: top; }}
    .row {{ display: flex; justify-content: space-between; margin: 2px 0; }}
    .key {{ font-size: 9px; word-break: break-word; letter-spacing: 0.3px; }}
    .qr-box {{ border: 1px solid #111; width: 96px; height: 96px; margin: 8px auto; display: flex; align-items: center; justify-content: center; font-size: 9px; text-align: center; }}
  </style>
</head>
<body>
  <div class="center bold">{razao}</div>
  <div class="center">CNPJ: {cnpj_fmt} | IE: {ie}</div>
  <div class="center">DANFE NFC-e - Documento Auxiliar da Nota Fiscal de Consumidor Eletrônica</div>
  {status_banner}
  <div class="divider"></div>
  <table>
    <tbody>{rows_html}</tbody>
  </table>
  <div class="divider"></div>
  <div class="row"><span>Desconto</span><span>R$ {float(doc.discount_amount or 0):.2f}</span></div>
  <div class="row bold"><span>VALOR TOTAL</span><span>R$ {float(doc.total_products_amount or 0):.2f}</span></div>
  <div class="divider"></div>
  <div class="bold">FORMA DE PAGAMENTO</div>
  {pay_html}
  <div class="divider"></div>
  <div class="center bold">Consulte pela Chave de Acesso</div>
  <div class="center key">{chave_grouped}</div>
  <div class="qr-box">QR CODE<br/>NFC-e MOCK<br/>#{doc.numero or 1}</div>
  <div class="divider"></div>
  <div class="center">{cpf_line}</div>
  <div class="center">NFC-e nº {str(doc.numero or 1).zfill(6)} Série {str(doc.serie or 1).zfill(3)}</div>
  <div class="center">Emitida em {auth_str} (Brasília)</div>
  <div class="center">Protocolo: {html.escape(doc.protocolo or "N/A")}</div>
</body>
</html>"""


class MockFiscalProvider(FiscalProvider):
    """
    Provedor simulado completo para desenvolvimento, staging e testes automatizados.
    Gatilhos determinísticos para teste de fallback e erro:
      - CPF '00000000001' ou item com NCM '00000000': simula rejeição SEFAZ (cStat 778).
      - CPF '00000000002': simula timeout de comunicação com SEFAZ/Focus.
    """

    provider_name = "mock"

    def sync_company(
        self,
        config: TenantFiscalConfig,
        *,
        csc_token: str | None,
        tenant_address: dict[str, str | None],
    ) -> CompanySyncResult:
        cnpj_digits = only_digits(config.cnpj) or f"tenant{config.tenant_id}"
        return CompanySyncResult(
            external_company_id=f"mock-company-{config.tenant_id}-{cnpj_digits[-4:]}",
            token_homologacao=f"mock_tok_hom_{config.tenant_id}",
            token_producao=f"mock_tok_prod_{config.tenant_id}",
            raw_response={"status": "synced", "provider": "mock"},
        )

    def upload_certificate(
        self,
        config: TenantFiscalConfig,
        *,
        pfx_bytes: bytes,
        password: str,
    ) -> dict[str, Any]:
        return {
            "status": "uploaded",
            "provider": "mock",
            "bytes_received": len(pfx_bytes),
        }

    def deactivate_company(self, config: TenantFiscalConfig) -> None:
        return None

    def emit_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        payload: PreparedNfcePayload,
        company_token: str | None,
    ) -> EmissionResult:
        serialized_request = self._build_request_snapshot(ref, config, payload)

        # Gatilho 1: Simulação de Timeout / SEFAZ indisponível
        if payload.customer_cpf == "00000000002":
            raise FiscalTimeoutError(
                "Simulação (Mock): tempo limite excedido ao comunicar com a SEFAZ.",
                details={"ref": ref, "simulated": True},
            )

        # Gatilho 2: Simulação de Rejeição SEFAZ (cStat 778 - NCM inexistente)
        if payload.customer_cpf == "00000000001" or any(i.ncm == "00000000" for i in payload.items):
            raise FiscalSefazRejectionError(
                translate_sefaz_message("778", "Rejeição: Informado NCM inexistente"),
                sefaz_status_code="778",
                sefaz_message="Rejeição: Informado NCM inexistente [simulado no Mock]",
                details={"ref": ref, "simulated": True},
            )

        numero = config.nfce_next_number or 1
        serie = config.nfce_serie or 1
        chave = generate_mock_access_key(
            ibge_code=config.codigo_municipio_ibge,
            cnpj=config.cnpj,
            serie=serie,
            numero=numero,
            ref=ref,
        )
        now_utc = datetime.now(timezone.utc)
        protocolo = f"135{now_utc.strftime('%y%m%d%H%M%S')}"
        qrcode_url = f"https://homologacao.nfce.fazenda.sp.gov.br/qrcode?p={chave}|2|2|1|MOCKHASH"

        return EmissionResult(
            status="authorized",
            numero=numero,
            serie=serie,
            chave_acesso=chave,
            protocolo=protocolo,
            danfe_url=None,  # Servido dinamicamente por /api/v1/fiscal/documents/{id}/danfe
            xml_url=f"mock://xml/{chave}.xml",
            qrcode_url=qrcode_url,
            sefaz_status_code="100",
            sefaz_message="Autorizado o uso da NF-e (Simulação Mock)",
            authorized_at=now_utc,
            raw_request=serialized_request,
            raw_response={
                "status": "autorizado",
                "status_sefaz": "100",
                "mensagem_sefaz": "Autorizado o uso da NF-e (Simulação Mock)",
                "chave_nfe": f"NFe{chave}",
                "numero": str(numero),
                "serie": str(serie),
                "protocolo": protocolo,
                "qrcode_url": qrcode_url,
            },
        )

    def query_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> EmissionResult:
        numero = config.nfce_next_number or 1
        serie = config.nfce_serie or 1
        chave = generate_mock_access_key(
            ibge_code=config.codigo_municipio_ibge,
            cnpj=config.cnpj,
            serie=serie,
            numero=numero,
            ref=ref,
        )
        now_utc = datetime.now(timezone.utc)
        protocolo = f"135{now_utc.strftime('%y%m%d%H%M%S')}"
        return EmissionResult(
            status="authorized",
            numero=numero,
            serie=serie,
            chave_acesso=chave,
            protocolo=protocolo,
            xml_url=f"mock://xml/{chave}.xml",
            qrcode_url=f"https://homologacao.nfce.fazenda.sp.gov.br/qrcode?p={chave}|2|2|1|MOCKHASH",
            sefaz_status_code="100",
            sefaz_message="Autorizado o uso da NF-e (Reconciliado via Mock)",
            authorized_at=now_utc,
            raw_response={"status": "autorizado", "reconciled": True, "ref": ref},
        )

    def cancel_nfce(
        self,
        *,
        ref: str,
        reason: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> CancellationResult:
        now_utc = datetime.now(timezone.utc)
        return CancellationResult(
            status="cancelled",
            sefaz_status_code="135",
            sefaz_message="Evento registrado e vinculado a NF-e (Cancelamento Mock)",
            cancel_xml_url=f"mock://xml/cancel-{ref}.xml",
            cancelled_at=now_utc,
            raw_response={
                "status": "cancelado",
                "status_sefaz": "135",
                "justificativa": reason,
            },
        )

    def _build_request_snapshot(
        self,
        ref: str,
        config: TenantFiscalConfig,
        payload: PreparedNfcePayload,
    ) -> dict[str, Any]:
        return {
            "ref": ref,
            "environment": config.environment,
            "customer_cpf": payload.customer_cpf,
            "gross_products_total": float(payload.gross_products_total),
            "products_discount": float(payload.products_discount),
            "net_products_total": float(payload.net_products_total),
            "items": [
                {
                    "item_number": item.item_number,
                    "product_id": item.product_id,
                    "code": item.code,
                    "description": item.description,
                    "ncm": item.ncm,
                    "cfop": item.cfop,
                    "csosn": item.csosn,
                    "cest": item.cest,
                    "origem": item.origem,
                    "unit": item.unit,
                    "quantity": float(item.quantity),
                    "unit_price": float(item.unit_price),
                    "discount_amount": float(item.discount_amount),
                    "net_subtotal": float(item.net_subtotal),
                }
                for item in payload.items
            ],
            "payments": [
                {
                    "sefaz_code": p.sefaz_code,
                    "original_method": p.original_method,
                    "amount": float(p.amount),
                }
                for p in payload.payments
            ],
        }
