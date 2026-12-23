import base64
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config.settings import settings
from app.modules.fiscal.exceptions import (
    FiscalAuthError,
    FiscalProviderUnavailableError,
    FiscalSefazRejectionError,
    FiscalTimeoutError,
)
from app.modules.fiscal.models import TenantFiscalConfig
from app.modules.fiscal.providers.base import (
    CancellationResult,
    CompanySyncResult,
    EmissionResult,
    FiscalProvider,
)
from app.modules.fiscal.telemetry import add_fiscal_breadcrumb
from app.modules.fiscal.validator import PreparedNfcePayload, only_digits, translate_sefaz_message
from app.utils.timezone import get_brazil_now

FOCUS_BASE_URLS: dict[str, str] = {
    "homologacao": "https://homologacao.focusnfe.com.br",
    "producao": "https://api.focusnfe.com.br",
}


class FocusNFeProvider(FiscalProvider):
    """
    Adapter oficial para a Focus NFe API v2 (NFC-e Modelo 65 + Empresas Multi-CNPJ).
    Documentação: https://doc.focusnfe.com.br/
    """

    provider_name = "focus_nfe"

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._injected_client = http_client

    def _get_base_url(self, environment: str) -> str:
        return FOCUS_BASE_URLS.get(environment, FOCUS_BASE_URLS["homologacao"])

    def _build_client(self, token: str) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        timeout = httpx.Timeout(
            connect=5.0,
            read=float(settings.FISCAL_HTTP_TIMEOUT_SECONDS),
            write=10.0,
            pool=5.0,
        )
        return httpx.Client(auth=(token, ""), timeout=timeout)

    def _require_reseller_token(self) -> str:
        token = (settings.FOCUS_NFE_RESELLER_TOKEN or "").strip()
        if not token:
            raise FiscalAuthError(
                "FOCUS_NFE_RESELLER_TOKEN não configurado no servidor.",
                error_code="MISSING_FOCUS_RESELLER_TOKEN",
            )
        return token

    def _resolve_company_token(
        self,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> str:
        if company_token:
            return company_token
        fallback = (settings.FOCUS_NFE_RESELLER_TOKEN or "").strip()
        if fallback:
            return fallback
        raise FiscalAuthError(
            "Token da empresa na Focus NFe não configurado. Salve as Configurações Fiscais para sincronizar.",
            error_code="MISSING_FOCUS_COMPANY_TOKEN",
        )

    def sync_company(
        self,
        config: TenantFiscalConfig,
        *,
        csc_token: str | None,
        tenant_address: dict[str, str | None],
    ) -> CompanySyncResult:
        reseller_token = self._require_reseller_token()
        cnpj = only_digits(config.cnpj)
        base_url = self._get_base_url("producao")  # API de empresas /v2/empresas fica na raiz da conta mestre

        body: dict[str, Any] = {
            "nome": config.razao_social,
            "nome_fantasia": config.nome_fantasia or config.razao_social,
            "cnpj": cnpj,
            "inscricao_estadual": only_digits(config.inscricao_estadual),
            "regime_tributario": config.regime_tributario,
            "habilita_nfce": True,
            "serie_nfce_homologacao": config.nfce_serie,
            "proximo_numero_nfce_homologacao": config.nfce_next_number,
            "serie_nfce_producao": config.nfce_serie,
            "proximo_numero_nfce_producao": config.nfce_next_number,
            "logradouro": tenant_address.get("street") or "Nao informado",
            "numero": tenant_address.get("number") or "S/N",
            "bairro": tenant_address.get("neighborhood") or "Centro",
            "municipio": tenant_address.get("city") or "",
            "uf": (tenant_address.get("state") or "").upper(),
            "cep": only_digits(tenant_address.get("cep")),
        }
        if tenant_address.get("complement"):
            body["complemento"] = tenant_address["complement"]

        if config.csc_id and csc_token:
            if config.environment == "producao":
                body["csc_nfce_producao"] = csc_token
                body["id_token_nfce_producao"] = config.csc_id
            else:
                body["csc_nfce_homologacao"] = csc_token
                body["id_token_nfce_homologacao"] = config.csc_id

        add_fiscal_breadcrumb(
            "Sincronizando empresa na Focus NFe",
            operation="sync_company",
            provider=self.provider_name,
            data={"cnpj_tail": cnpj[-4:] if cnpj else None},
        )

        client = self._build_client(reseller_token)
        should_close = self._injected_client is None
        try:
            if config.focus_company_id:
                resp = client.put(f"{base_url}/v2/empresas/{config.focus_company_id}", json=body)
                if resp.status_code == 404:
                    # Empresa foi excluída manualmente no painel da Focus NFe -> recria automaticamente
                    resp = client.post(f"{base_url}/v2/empresas", json=body)
                    if resp.status_code == 422 and cnpj:
                        existing_id = self._find_existing_company_id(client, base_url, cnpj)
                        if existing_id:
                            resp = client.put(f"{base_url}/v2/empresas/{existing_id}", json=body)
            else:
                resp = client.post(f"{base_url}/v2/empresas", json=body)
                if resp.status_code == 422 and cnpj:
                    # Caso o CNPJ já exista na conta Focus (ex: banco local resetado), reaproveita o cadastro
                    existing_id = self._find_existing_company_id(client, base_url, cnpj)
                    if existing_id:
                        resp = client.put(f"{base_url}/v2/empresas/{existing_id}", json=body)
            data = self._handle_response(resp, operation="sync_company")
            return CompanySyncResult(
                external_company_id=str(data.get("id") or config.focus_company_id or cnpj),
                token_homologacao=data.get("token_homologacao"),
                token_producao=data.get("token_producao"),
                raw_response=data,
            )
        except httpx.TimeoutException as exc:
            raise FiscalTimeoutError("Tempo limite excedido ao sincronizar empresa na Focus NFe.") from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(f"Erro de conexão com a Focus NFe: {exc}") from exc
        finally:
            if should_close:
                client.close()

    def upload_certificate(
        self,
        config: TenantFiscalConfig,
        *,
        pfx_bytes: bytes,
        password: str,
    ) -> dict[str, Any]:
        reseller_token = self._require_reseller_token()
        company_ref = config.focus_company_id or only_digits(config.cnpj)
        base_url = self._get_base_url("producao")

        payload = {
            "arquivo_certificado_base64": base64.b64encode(pfx_bytes).decode("ascii"),
            "senha_certificado": password,
        }

        client = self._build_client(reseller_token)
        should_close = self._injected_client is None
        try:
            resp = client.put(f"{base_url}/v2/empresas/{company_ref}", json=payload)
            return self._handle_response(resp, operation="upload_certificate")
        except httpx.TimeoutException as exc:
            raise FiscalTimeoutError("Tempo limite excedido ao enviar certificado A1 para a Focus NFe.") from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(f"Erro de conexão ao enviar certificado para a Focus NFe: {exc}") from exc
        finally:
            if should_close:
                client.close()

    def deactivate_company(self, config: TenantFiscalConfig) -> None:
        if not config.focus_company_id:
            return
        reseller_token = (settings.FOCUS_NFE_RESELLER_TOKEN or "").strip()
        if not reseller_token:
            return
        base_url = self._get_base_url("producao")
        client = self._build_client(reseller_token)
        should_close = self._injected_client is None
        try:
            resp = client.delete(f"{base_url}/v2/empresas/{config.focus_company_id}")
            if resp.status_code not in (200, 204, 404):
                self._handle_response(resp, operation="deactivate_company")
        except httpx.TimeoutException as exc:
            raise FiscalTimeoutError("Tempo limite ao desativar empresa na Focus NFe.") from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(f"Erro de conexão ao desativar empresa na Focus NFe: {exc}") from exc
        finally:
            if should_close:
                client.close()

    def emit_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        payload: PreparedNfcePayload,
        company_token: str | None,
    ) -> EmissionResult:
        token = self._resolve_company_token(config, company_token)
        base_url = self._get_base_url(config.environment)
        focus_body = self._build_focus_nfce_payload(config, payload)

        add_fiscal_breadcrumb(
            "Enviando NFC-e para Focus NFe",
            operation="emit_nfce",
            provider=self.provider_name,
            data={"ref": ref, "environment": config.environment, "items_count": len(payload.items)},
        )

        client = self._build_client(token)
        should_close = self._injected_client is None
        try:
            resp = client.post(f"{base_url}/v2/nfce", params={"ref": ref}, json=focus_body)
            data = self._handle_response(resp, operation="emit_nfce")
            return self._parse_emission_response(data, base_url=base_url, raw_request=focus_body)
        except httpx.TimeoutException as exc:
            # Fallback de idempotência: verificar se a Focus recebeu e processou antes do timeout
            add_fiscal_breadcrumb(
                "Timeout no POST /v2/nfce — tentando reconciliação idempotente via GET",
                operation="emit_nfce_timeout_recovery",
                provider=self.provider_name,
                data={"ref": ref},
                level="warning",
            )
            try:
                recovery_resp = client.get(f"{base_url}/v2/nfce/{ref}", params={"completa": 1})
                if recovery_resp.status_code == 200:
                    recovery_data = recovery_resp.json()
                    return self._parse_emission_response(
                        recovery_data,
                        base_url=base_url,
                        raw_request=focus_body,
                    )
            except Exception:
                pass
            raise FiscalTimeoutError(
                "Tempo limite excedido ao comunicar com a Focus NFe/SEFAZ. A venda foi salva e o cupom ficou pendente para reenvio.",
                details={"ref": ref},
            ) from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(
                f"Falha de rede ao comunicar com a Focus NFe: {exc}",
                details={"ref": ref},
            ) from exc
        finally:
            if should_close:
                client.close()

    def query_nfce(
        self,
        *,
        ref: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> EmissionResult:
        token = self._resolve_company_token(config, company_token)
        base_url = self._get_base_url(config.environment)
        client = self._build_client(token)
        should_close = self._injected_client is None
        try:
            resp = client.get(f"{base_url}/v2/nfce/{ref}", params={"completa": 1})
            data = self._handle_response(resp, operation="query_nfce")
            return self._parse_emission_response(data, base_url=base_url, raw_request={})
        except httpx.TimeoutException as exc:
            raise FiscalTimeoutError("Tempo limite ao consultar NFC-e na Focus NFe.", details={"ref": ref}) from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(f"Falha de rede ao consultar Focus NFe: {exc}", details={"ref": ref}) from exc
        finally:
            if should_close:
                client.close()

    def cancel_nfce(
        self,
        *,
        ref: str,
        reason: str,
        config: TenantFiscalConfig,
        company_token: str | None,
    ) -> CancellationResult:
        token = self._resolve_company_token(config, company_token)
        base_url = self._get_base_url(config.environment)
        client = self._build_client(token)
        should_close = self._injected_client is None
        try:
            resp = client.request("DELETE", f"{base_url}/v2/nfce/{ref}", json={"justificativa": reason})
            data = self._handle_response(resp, operation="cancel_nfce")
            status_raw = str(data.get("status", "")).lower()
            sefaz_code = str(data.get("status_sefaz") or "") or None
            sefaz_msg = data.get("mensagem_sefaz")
            if status_raw in ("cancelado", "ok"):
                cancel_xml = self._join_url(base_url, data.get("caminho_xml_cancelamento"))
                return CancellationResult(
                    status="cancelled",
                    sefaz_status_code=sefaz_code or "135",
                    sefaz_message=sefaz_msg or "Cancelamento homologado pela SEFAZ",
                    cancel_xml_url=cancel_xml,
                    cancelled_at=datetime.now(timezone.utc),
                    raw_response=data,
                )
            raise FiscalSefazRejectionError(
                translate_sefaz_message(sefaz_code, sefaz_msg),
                sefaz_status_code=sefaz_code,
                sefaz_message=sefaz_msg,
                details={"ref": ref, "raw": data},
            )
        except httpx.TimeoutException as exc:
            raise FiscalTimeoutError("Tempo limite ao cancelar NFC-e na Focus NFe.", details={"ref": ref}) from exc
        except httpx.RequestError as exc:
            raise FiscalProviderUnavailableError(f"Falha de rede ao cancelar NFC-e: {exc}", details={"ref": ref}) from exc
        finally:
            if should_close:
                client.close()

    def _build_focus_nfce_payload(
        self,
        config: TenantFiscalConfig,
        payload: PreparedNfcePayload,
    ) -> dict[str, Any]:
        now_br = get_brazil_now().replace(microsecond=0).isoformat()
        body: dict[str, Any] = {
            "natureza_operacao": "VENDA DE MERCADORIA",
            "data_emissao": now_br,
            "tipo_documento": 1,       # 1 = Saída
            "local_destino": 1,        # 1 = Operação interna
            "finalidade_emissao": 1,   # 1 = Normal
            "consumidor_final": 1,     # 1 = Sim
            "presenca_comprador": 1,   # 1 = Operação presencial
            "modalidade_frete": 9,     # 9 = Sem frete
            "cnpj_emitente": only_digits(config.cnpj),
            "items": [],
            "formas_pagamento": [],
        }

        if payload.customer_cpf:
            if len(payload.customer_cpf) == 11:
                body["cpf_destinatario"] = payload.customer_cpf
            elif len(payload.customer_cpf) == 14:
                body["cnpj_destinatario"] = payload.customer_cpf

        for item in payload.items:
            focus_item: dict[str, Any] = {
                "numero_item": item.item_number,
                "codigo_produto": item.code,
                "descricao": item.description,
                "codigo_ncm": item.ncm,
                "cfop": item.cfop,
                "unidade_comercial": item.unit,
                "quantidade_comercial": float(item.quantity),
                "valor_unitario_comercial": float(item.unit_price),
                "unidade_tributavel": item.unit,
                "quantidade_tributavel": float(item.quantity),
                "valor_unitario_tributavel": float(item.unit_price),
                "valor_bruto": float(item.gross_subtotal),
                "icms_origem": item.origem,
                "icms_situacao_tributaria": item.csosn,
                "pis_situacao_tributaria": "07",
                "cofins_situacao_tributaria": "07",
            }
            if item.discount_amount > 0:
                focus_item["valor_desconto"] = float(item.discount_amount)
            if item.cest:
                focus_item["cest"] = item.cest
            if item.barcode and len(item.barcode) in (8, 12, 13, 14):
                focus_item["codigo_barras_comercial"] = item.barcode
                focus_item["codigo_barras_tributavel"] = item.barcode
            body["items"].append(focus_item)

        for pay in payload.payments:
            body["formas_pagamento"].append(
                {
                    "forma_pagamento": pay.sefaz_code,
                    "valor_pagamento": float(pay.amount),
                }
            )

        return body

    def _handle_response(self, resp: httpx.Response, *, operation: str) -> dict[str, Any]:
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"raw_text": resp.text[:500]}

        if resp.status_code in (401, 403):
            raise FiscalAuthError(
                "Credenciais da Focus NFe inválidas ou sem permissão.",
                details={"http_status": resp.status_code, "operation": operation},
            )

        if resp.status_code >= 500:
            raise FiscalProviderUnavailableError(
                "A Focus NFe/SEFAZ retornou erro interno temporário. A venda foi salva e você pode reenviar o cupom.",
                details={"http_status": resp.status_code, "operation": operation, "body": data},
            )

        if resp.status_code in (400, 422):
            sefaz_code = str(data.get("status_sefaz") or data.get("codigo") or "") or None
            sefaz_msg = data.get("mensagem_sefaz") or data.get("mensagem")
            raise FiscalSefazRejectionError(
                translate_sefaz_message(sefaz_code, sefaz_msg),
                sefaz_status_code=sefaz_code,
                sefaz_message=sefaz_msg,
                details={"http_status": resp.status_code, "body": data},
            )

        if resp.status_code >= 400:
            raise FiscalProviderUnavailableError(
                f"Resposta inesperada ({resp.status_code}) da Focus NFe em {operation}.",
                details={"http_status": resp.status_code, "body": data},
            )

        return data if isinstance(data, dict) else {"data": data}

    def _parse_emission_response(
        self,
        data: dict[str, Any],
        *,
        base_url: str,
        raw_request: dict[str, Any],
    ) -> EmissionResult:
        raw_status = str(data.get("status", "")).lower()
        sefaz_code = str(data.get("status_sefaz") or "") or None
        sefaz_msg = data.get("mensagem_sefaz") or data.get("mensagem")

        if raw_status == "erro_autorizacao":
            raise FiscalSefazRejectionError(
                translate_sefaz_message(sefaz_code, sefaz_msg),
                sefaz_status_code=sefaz_code,
                sefaz_message=sefaz_msg,
                details={"raw": data},
            )

        chave_raw = str(data.get("chave_nfe") or "")
        chave = only_digits(chave_raw) if chave_raw else None
        if chave and len(chave) > 44:
            chave = chave[-44:]

        numero = int(data["numero"]) if data.get("numero") is not None else None
        serie = int(data["serie"]) if data.get("serie") is not None else None

        if raw_status == "autorizado":
            mapped_status = "authorized"
            auth_at = datetime.now(timezone.utc)
        elif raw_status in ("processando_autorizacao", "processando"):
            mapped_status = "processing"
            auth_at = None
        elif raw_status == "cancelado":
            mapped_status = "cancelled"
            auth_at = None
        else:
            mapped_status = "processing"
            auth_at = None

        return EmissionResult(
            status=mapped_status,
            numero=numero,
            serie=serie,
            chave_acesso=chave,
            protocolo=str(data.get("protocolo") or "") or None,
            danfe_url=self._join_url(base_url, data.get("caminho_danfe")),
            xml_url=self._join_url(base_url, data.get("caminho_xml_nota_fiscal")),
            qrcode_url=data.get("qrcode_url"),
            sefaz_status_code=sefaz_code,
            sefaz_message=sefaz_msg,
            authorized_at=auth_at,
            raw_request=raw_request,
            raw_response=data,
        )

    @staticmethod
    def _find_existing_company_id(
        client: httpx.Client,
        base_url: str,
        cnpj: str,
    ) -> str | None:
        try:
            lookup = client.get(f"{base_url}/v2/empresas", params={"cnpj": cnpj})
            if lookup.status_code != 200:
                return None
            payload = lookup.json()
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict) and only_digits(str(item.get("cnpj") or "")) == cnpj:
                        if item.get("id"):
                            return str(item["id"])
            elif isinstance(payload, dict) and payload.get("id"):
                return str(payload["id"])
        except Exception:
            return None
        return None

    @staticmethod
    def _join_url(base_url: str, path: str | None) -> str | None:
        if not path:
            return None
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{base_url.rstrip('/')}/{path.lstrip('/')}"
