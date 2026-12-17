from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import re

from app.modules.fiscal.exceptions import FiscalValidationError
from app.modules.fiscal.models import TenantFiscalConfig
from app.modules.products.models import Product
from app.modules.sales.models import Sale, SaleItem

TWO_PLACES = Decimal("0.01")

# Mapeamento dos métodos de pagamento do DataPet para tabela tPag da SEFAZ (NFC-e 4.0)
PAYMENT_METHOD_TO_SEFAZ_TPAG: dict[str, str] = {
    "money": "01",        # Dinheiro
    "credit_card": "03",  # Cartão de Crédito
    "debit_card": "04",   # Cartão de Débito
    "pix": "17",          # Pagamento Instantâneo (PIX)
    "package": "99",      # Outros
    "other": "99",        # Outros
}

# Mapeamento amigável de códigos de rejeição comuns da SEFAZ para mensagens claras no PDV
SEFAZ_FRIENDLY_MESSAGES: dict[str, str] = {
    "204": "Duplicidade de NFC-e: este número de cupom já foi autorizado anteriormente na SEFAZ.",
    "217": "NFC-e não localizada na base da SEFAZ.",
    "225": "Falha de schema XML na SEFAZ. Verifique o cadastro fiscal dos produtos e da empresa.",
    "280": "Certificado digital vencido ou inválido. Atualize o certificado A1 nas Configurações Fiscais.",
    "302": "Irregularidade fiscal do emitente junto à SEFAZ do estado.",
    "501": "Prazo de cancelamento excedido na SEFAZ (máximo de 30 minutos após a autorização).",
    "539": "Duplicidade de NFC-e com diferença na chave de acesso. Incremente a numeração nas Configurações Fiscais.",
    "778": "NCM inexistente na tabela oficial da Receita Federal. Revise o NCM dos produtos desta venda.",
    "881": "Código CEST inválido ou incompatível com o NCM informado no produto.",
}


@dataclass(frozen=True)
class PreparedFiscalItem:
    item_number: int
    product_id: int
    code: str
    description: str
    ncm: str
    cfop: str
    csosn: str
    cest: str | None
    origem: str
    unit: str
    quantity: Decimal
    unit_price: Decimal
    gross_subtotal: Decimal
    discount_amount: Decimal
    net_subtotal: Decimal
    barcode: str | None


@dataclass(frozen=True)
class PreparedFiscalPayment:
    sefaz_code: str
    original_method: str
    amount: Decimal


@dataclass(frozen=True)
class PreparedNfcePayload:
    items: list[PreparedFiscalItem]
    payments: list[PreparedFiscalPayment]
    gross_products_total: Decimal
    products_discount: Decimal
    net_products_total: Decimal
    customer_cpf: str | None


def only_digits(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\D+", "", value)


def is_valid_cpf(cpf: str) -> bool:
    digits = only_digits(cpf)
    if len(digits) != 11 or digits == digits[0] * 11:
        return False

    for check_len in (9, 10):
        total = sum(int(digits[i]) * (check_len + 1 - i) for i in range(check_len))
        remainder = (total * 10) % 11
        expected = 0 if remainder == 10 else remainder
        if int(digits[check_len]) != expected:
            return False
    return True


def is_valid_cnpj(cnpj: str) -> bool:
    digits = only_digits(cnpj)
    if len(digits) != 14 or digits == digits[0] * 14:
        return False

    weights_1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    weights_2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]

    for weights, idx in ((weights_1, 12), (weights_2, 13)):
        total = sum(int(digits[i]) * weights[i] for i in range(len(weights)))
        remainder = total % 11
        expected = 0 if remainder < 2 else 11 - remainder
        if int(digits[idx]) != expected:
            return False
    return True


def translate_sefaz_message(code: str | None, raw_message: str | None) -> str:
    if code and str(code) in SEFAZ_FRIENDLY_MESSAGES:
        return SEFAZ_FRIENDLY_MESSAGES[str(code)]
    if raw_message:
        return raw_message
    return "A SEFAZ rejeitou a emissão da NFC-e. Revise os dados fiscais e tente novamente."


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def validate_tenant_fiscal_ready(
    config: TenantFiscalConfig | None,
    *,
    effective_provider: str,
) -> None:
    if not config or config.addon_status != "active":
        raise FiscalValidationError(
            "O módulo Cupom Fiscal (NFC-e) não está ativado para esta loja. Ative-o em Configurações > Assinatura.",
            error_code="FISCAL_ADDON_INACTIVE",
        )

    if not config.is_enabled:
        raise FiscalValidationError(
            "A emissão de NFC-e está desativada nas Configurações Fiscais.",
            error_code="FISCAL_DISABLED",
        )

    cnpj = only_digits(config.cnpj)
    if not cnpj or (effective_provider != "mock" and not is_valid_cnpj(cnpj)):
        raise FiscalValidationError(
            "CNPJ inválido ou não configurado nas Configurações Fiscais.",
            error_code="INVALID_TENANT_CNPJ",
        )
    if len(cnpj) != 14:
        raise FiscalValidationError(
            "O CNPJ da loja deve conter 14 dígitos.",
            error_code="INVALID_TENANT_CNPJ",
        )

    if not (config.razao_social or "").strip():
        raise FiscalValidationError(
            "Informe a Razão Social nas Configurações Fiscais antes de emitir cupons.",
            error_code="MISSING_RAZAO_SOCIAL",
        )

    if not only_digits(config.inscricao_estadual):
        raise FiscalValidationError(
            "Informe a Inscrição Estadual (IE) nas Configurações Fiscais.",
            error_code="MISSING_IE",
        )

    ibge = only_digits(config.codigo_municipio_ibge)
    if len(ibge) != 7:
        raise FiscalValidationError(
            "Informe o Código IBGE do município (7 dígitos) nas Configurações Fiscais.",
            error_code="INVALID_IBGE",
        )

    if effective_provider != "mock":
        # Em homologação com token manual da Focus (empresa já configurada no painel gratuito da Focus),
        # o certificado A1 e o CSC ficam cadastrados diretamente no painel da Focus NFe.
        has_direct_focus_sandbox_token = (
            effective_provider == "focus_nfe"
            and config.environment == "homologacao"
            and bool(config.focus_token_homologacao_encrypted)
        )
        if not has_direct_focus_sandbox_token:
            if not config.csc_id or not config.csc_token_encrypted:
                raise FiscalValidationError(
                    "Informe o ID e o Token CSC da SEFAZ nas Configurações Fiscais para emitir NFC-e.",
                    error_code="MISSING_CSC",
                )
            if not config.certificate_uploaded_at:
                raise FiscalValidationError(
                    "Faça o upload do Certificado Digital A1 (.pfx) antes de emitir NFC-e.",
                    error_code="MISSING_CERTIFICATE",
                )

    if config.certificate_expires_at:
        now_utc = datetime.now(timezone.utc)
        expires = config.certificate_expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now_utc:
            raise FiscalValidationError(
                "O Certificado Digital A1 está vencido. Envie um certificado renovado nas Configurações Fiscais.",
                error_code="CERTIFICATE_EXPIRED",
            )


def prepare_nfce_payload(
    *,
    sale: Sale,
    products_by_id: dict[int, Product],
    config: TenantFiscalConfig,
    customer_cpf: str | None = None,
    effective_provider: str = "mock",
) -> PreparedNfcePayload:
    """
    Valida todos os itens de produto da venda, aplica rateio proporcional de desconto
    e pagamentos em vendas mistas (produtos + serviços) com aritmética Decimal exata.
    """
    validate_tenant_fiscal_ready(config, effective_provider=effective_provider)

    if sale.status == "canceled":
        raise FiscalValidationError(
            "Não é possível emitir NFC-e para uma venda cancelada.",
            error_code="SALE_CANCELED",
        )

    # Validar CPF/CNPJ do consumidor quando informado
    cleaned_cpf: str | None = None
    if customer_cpf and only_digits(customer_cpf):
        digits = only_digits(customer_cpf)
        # No mock permitimos os CPFs especiais de simulação (00000000001 / 00000000002)
        is_mock_trigger = effective_provider == "mock" and digits in {"00000000001", "00000000002"}
        if not is_mock_trigger:
            if len(digits) == 11 and not is_valid_cpf(digits):
                raise FiscalValidationError(
                    "CPF do consumidor inválido. Corrija o número ou deixe em branco para consumidor não identificado.",
                    error_code="INVALID_CUSTOMER_CPF",
                )
            elif len(digits) == 14 and not is_valid_cnpj(digits):
                raise FiscalValidationError(
                    "CNPJ do consumidor inválido.",
                    error_code="INVALID_CUSTOMER_CNPJ",
                )
            elif len(digits) not in (11, 14):
                raise FiscalValidationError(
                    "CPF/CNPJ do consumidor deve conter 11 ou 14 dígitos.",
                    error_code="INVALID_CUSTOMER_CPF",
                )
        cleaned_cpf = digits

    active_items: list[SaleItem] = [
        item for item in (sale.items or []) if getattr(item, "status", "active") == "active"
    ]
    product_items: list[SaleItem] = [
        item for item in active_items if item.item_type == "product"
    ]

    if not product_items:
        raise FiscalValidationError(
            "Esta venda não possui produtos elegíveis para emissão de NFC-e (apenas serviços/pacotes).",
            error_code="NO_PRODUCT_ITEMS",
        )

    all_items_gross = sum((Decimal(str(item.subtotal)) for item in active_items), Decimal("0.00"))
    products_gross = sum((Decimal(str(item.subtotal)) for item in product_items), Decimal("0.00"))
    if products_gross <= Decimal("0.00"):
        raise FiscalValidationError(
            "O valor total dos produtos desta venda deve ser maior que zero para emitir NFC-e.",
            error_code="ZERO_PRODUCTS_TOTAL",
        )

    sale_discount = Decimal(str(sale.discount_amount or 0))
    if sale_discount > Decimal("0.00") and all_items_gross > Decimal("0.00"):
        products_discount = _quantize((sale_discount * products_gross) / all_items_gross)
        if products_discount >= products_gross:
            products_discount = _quantize(products_gross - Decimal("0.01"))
    else:
        products_discount = Decimal("0.00")

    net_products_total = _quantize(products_gross - products_discount)

    # Preparar e validar cada item de produto com rateio exato de desconto
    prepared_items: list[PreparedFiscalItem] = []
    allocated_discount = Decimal("0.00")

    for idx, sale_item in enumerate(product_items, start=1):
        product = products_by_id.get(sale_item.item_id)
        if not product:
            raise FiscalValidationError(
                f"Produto '{sale_item.name}' (ID {sale_item.item_id}) não encontrado no catálogo para leitura dos dados fiscais.",
                error_code="PRODUCT_NOT_FOUND",
            )

        ncm = only_digits(product.ncm)
        if len(ncm) != 8:
            raise FiscalValidationError(
                f"Produto '{product.name}' está sem NCM válido (8 dígitos). Atualize o cadastro do produto para emitir o cupom.",
                error_code="INVALID_PRODUCT_NCM",
                details={"product_id": product.id, "product_name": product.name},
            )

        cfop = only_digits(product.cfop or config.default_cfop or "5102")
        if len(cfop) != 4:
            raise FiscalValidationError(
                f"Produto '{product.name}' possui CFOP inválido ('{product.cfop}'). Utilize 4 dígitos (ex.: 5102 ou 5405).",
                error_code="INVALID_PRODUCT_CFOP",
                details={"product_id": product.id, "product_name": product.name},
            )

        csosn = only_digits(product.csosn or config.default_csosn or "102")
        if not csosn:
            csosn = "102"

        cest = only_digits(product.cest) or None
        if cest and len(cest) != 7:
            raise FiscalValidationError(
                f"Produto '{product.name}' possui CEST inválido (deve ter 7 dígitos).",
                error_code="INVALID_PRODUCT_CEST",
                details={"product_id": product.id, "product_name": product.name},
            )

        origem = only_digits(getattr(product, "origem", None) or config.default_origem or "0")
        if not origem or len(origem) > 1:
            origem = "0"

        item_gross = _quantize(Decimal(str(sale_item.subtotal)))
        if idx < len(product_items):
            item_discount = _quantize((products_discount * item_gross) / products_gross)
            allocated_discount += item_discount
        else:
            item_discount = _quantize(products_discount - allocated_discount)

        if item_discount < Decimal("0.00"):
            item_discount = Decimal("0.00")

        item_net = _quantize(item_gross - item_discount)
        quantity = Decimal(str(sale_item.quantity))
        unit_price = _quantize(Decimal(str(sale_item.unit_price)))

        prepared_items.append(
            PreparedFiscalItem(
                item_number=idx,
                product_id=product.id,
                code=(product.sku or str(product.id))[:60],
                description=(sale_item.name or product.name)[:120],
                ncm=ncm,
                cfop=cfop,
                csosn=csosn,
                cest=cest,
                origem=origem,
                unit=(product.unit or "UN")[:6].upper(),
                quantity=quantity,
                unit_price=unit_price,
                gross_subtotal=item_gross,
                discount_amount=item_discount,
                net_subtotal=item_net,
                barcode=only_digits(product.barcode) or None,
            )
        )

    # Rateio exato das formas de pagamento para bater com net_products_total no centavo
    raw_payments = list(sale.payments or [])
    if not raw_payments:
        prepared_payments = [
            PreparedFiscalPayment(
                sefaz_code=PAYMENT_METHOD_TO_SEFAZ_TPAG.get(sale.payment_method, "99"),
                original_method=sale.payment_method or "other",
                amount=net_products_total,
            )
        ]
    else:
        payments_total = sum((Decimal(str(p.amount)) for p in raw_payments), Decimal("0.00"))
        if payments_total <= Decimal("0.00"):
            prepared_payments = [
                PreparedFiscalPayment(
                    sefaz_code=PAYMENT_METHOD_TO_SEFAZ_TPAG.get(sale.payment_method, "99"),
                    original_method=sale.payment_method or "other",
                    amount=net_products_total,
                )
            ]
        else:
            prepared_payments = []
            allocated_payment = Decimal("0.00")
            for idx, p in enumerate(raw_payments, start=1):
                p_amount = Decimal(str(p.amount))
                if idx < len(raw_payments):
                    share = _quantize((net_products_total * p_amount) / payments_total)
                    allocated_payment += share
                else:
                    share = _quantize(net_products_total - allocated_payment)
                if share > Decimal("0.00"):
                    prepared_payments.append(
                        PreparedFiscalPayment(
                            sefaz_code=PAYMENT_METHOD_TO_SEFAZ_TPAG.get(p.payment_method, "99"),
                            original_method=p.payment_method,
                            amount=share,
                        )
                    )
            if not prepared_payments:
                prepared_payments = [
                    PreparedFiscalPayment(
                        sefaz_code="99",
                        original_method="other",
                        amount=net_products_total,
                    )
                ]

    return PreparedNfcePayload(
        items=prepared_items,
        payments=prepared_payments,
        gross_products_total=products_gross,
        products_discount=products_discount,
        net_products_total=net_products_total,
        customer_cpf=cleaned_cpf,
    )
