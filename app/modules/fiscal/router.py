from datetime import date
import hmac
import json

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config.database import get_db
from app.config.settings import settings
from app.modules.auth.dependencies import get_current_tenant, require_active_subscription, require_owner
from app.modules.fiscal.exceptions import FiscalError
from app.modules.fiscal.providers.mock_provider import render_mock_danfe_html
from app.modules.fiscal.schemas import (
    FiscalAddonActivateRequest,
    FiscalAddonPackageInfo,
    FiscalAddonStatusResponse,
    FiscalCancelRequest,
    FiscalCertificateUploadResponse,
    FiscalDocumentDetailResponse,
    FiscalDocumentListResponse,
    FiscalDocumentResponse,
    FiscalEmitRequest,
    FiscalReconcileSummaryResponse,
    TenantFiscalConfigResponse,
    TenantFiscalConfigUpdate,
)
from app.modules.fiscal.service import FiscalService

router = APIRouter(
    prefix="/fiscal",
    tags=["Fiscal (NFC-e)"],
    dependencies=[Depends(get_current_tenant)],
)

cron_router = APIRouter(
    prefix="/fiscal/cron",
    tags=["Fiscal (NFC-e) Cron"],
)


def _raise_http(exc: FiscalError) -> None:
    raise HTTPException(
        status_code=exc.http_status,
        detail={
            "message": exc.message,
            "error_code": exc.error_code,
            "sefaz_status_code": exc.sefaz_status_code,
            "details": exc.details,
        },
    )


# ─── Pacote Add-on Fiscal (valor zero por padrão) ─────────────────────────────


@router.get("/addon/catalog", response_model=list[FiscalAddonPackageInfo])
def get_fiscal_addon_catalog():
    return FiscalService().get_addon_catalog()


@router.get("/addon/status", response_model=FiscalAddonStatusResponse)
def get_fiscal_addon_status(request: Request, db: Session = Depends(get_db)):
    tenant_id = request.state.tenant_user.tenant_id
    return FiscalService().get_addon_status(db, tenant_id)


@router.post(
    "/addon/activate",
    response_model=FiscalAddonStatusResponse,
    dependencies=[Depends(require_owner), Depends(require_active_subscription)],
)
def activate_fiscal_addon(
    data: FiscalAddonActivateRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().activate_addon(db, tenant_id, package_id=data.package_id)
    except FiscalError as exc:
        _raise_http(exc)


@router.post(
    "/addon/deactivate",
    response_model=FiscalAddonStatusResponse,
    dependencies=[Depends(require_owner)],
)
def deactivate_fiscal_addon(request: Request, db: Session = Depends(get_db)):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().deactivate_addon(db, tenant_id)
    except FiscalError as exc:
        _raise_http(exc)


# ─── Configuração Fiscal & Certificado Digital ────────────────────────────────


@router.get("/config", response_model=TenantFiscalConfigResponse)
def get_fiscal_config(request: Request, db: Session = Depends(get_db)):
    tenant_id = request.state.tenant_user.tenant_id
    return FiscalService().get_config(db, tenant_id)


@router.put(
    "/config",
    response_model=TenantFiscalConfigResponse,
    dependencies=[Depends(require_owner), Depends(require_active_subscription)],
)
def update_fiscal_config(
    data: TenantFiscalConfigUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().update_config(db, tenant_id, data)
    except FiscalError as exc:
        _raise_http(exc)


@router.post(
    "/config/sync",
    response_model=TenantFiscalConfigResponse,
    dependencies=[Depends(require_owner), Depends(require_active_subscription)],
)
async def setup_and_sync_fiscal_config(
    request: Request,
    payload: str = Form(...),
    certificate_file: UploadFile | None = File(default=None),
    certificate_password: str | None = Form(default=None),
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        parsed_payload = json.loads(payload)
        data = TenantFiscalConfigUpdate.model_validate(parsed_payload)
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": f"Dados fiscais inválidos: {exc}", "error_code": "INVALID_PAYLOAD"},
        ) from exc

    pfx_bytes = await certificate_file.read() if certificate_file is not None else None
    try:
        return FiscalService().setup_and_sync_config(
            db,
            tenant_id,
            data,
            pfx_bytes=pfx_bytes or None,
            cert_password=certificate_password,
        )
    except FiscalError as exc:
        _raise_http(exc)


@router.post(
    "/config/certificate",
    response_model=FiscalCertificateUploadResponse,
    dependencies=[Depends(require_owner), Depends(require_active_subscription)],
)
async def upload_fiscal_certificate(
    request: Request,
    file: UploadFile = File(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    pfx_bytes = await file.read()
    try:
        return FiscalService().upload_certificate(
            db,
            tenant_id,
            pfx_bytes=pfx_bytes,
            password=password,
        )
    except FiscalError as exc:
        _raise_http(exc)


# ─── Emissão, Consulta, Reenvio, Cancelamento e DANFE ─────────────────────────


@router.post(
    "/sales/{sale_id}/emit",
    response_model=FiscalDocumentResponse,
    dependencies=[Depends(require_active_subscription)],
)
def emit_nfce_for_sale(
    sale_id: int,
    data: FiscalEmitRequest | None = None,
    request: Request = None,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().emit_nfce_for_sale(
            db,
            tenant_id,
            sale_id,
            customer_cpf=data.customer_cpf if data else None,
        )
    except FiscalError as exc:
        _raise_http(exc)


@router.get("/sales/{sale_id}/latest", response_model=FiscalDocumentResponse | None)
def get_latest_fiscal_document_for_sale(
    sale_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    return FiscalService().get_latest_for_sale(db, tenant_id, sale_id)


@router.get("/documents", response_model=FiscalDocumentListResponse)
def list_fiscal_documents(
    status: str | None = Query(default=None),
    sale_id: int | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    request: Request = None,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    items, total = FiscalService().list_documents(
        db,
        tenant_id,
        status=status,
        sale_id=sale_id,
        start_date=start_date,
        end_date=end_date,
        skip=skip,
        limit=limit,
    )
    return FiscalDocumentListResponse(
        items=items,
        total=total,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/documents/{document_id}", response_model=FiscalDocumentDetailResponse)
def get_fiscal_document_detail(
    document_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().get_document_detail(db, tenant_id, document_id)
    except FiscalError as exc:
        _raise_http(exc)


@router.post(
    "/documents/{document_id}/retry",
    response_model=FiscalDocumentResponse,
    dependencies=[Depends(require_active_subscription)],
)
def retry_fiscal_document(
    document_id: int,
    data: FiscalEmitRequest | None = None,
    request: Request = None,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().retry_document(
            db,
            tenant_id,
            document_id,
            customer_cpf=data.customer_cpf if data else None,
        )
    except FiscalError as exc:
        _raise_http(exc)


@router.post(
    "/documents/{document_id}/cancel",
    response_model=FiscalDocumentResponse,
    dependencies=[Depends(require_active_subscription)],
)
def cancel_fiscal_document(
    document_id: int,
    data: FiscalCancelRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    try:
        return FiscalService().cancel_document(
            db,
            tenant_id,
            document_id,
            reason=data.reason,
        )
    except FiscalError as exc:
        _raise_http(exc)


@router.get("/documents/{document_id}/danfe")
def get_fiscal_document_danfe(
    document_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    tenant_id = request.state.tenant_user.tenant_id
    service = FiscalService()
    doc = service.repository.get_document(db, tenant_id, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Documento fiscal não encontrado.")

    if doc.danfe_url and doc.danfe_url.startswith(("http://", "https://")):
        return RedirectResponse(url=doc.danfe_url)

    if doc.provider == "mock" and doc.status in ("authorized", "cancelled"):
        config = service.repository.get_config(db, tenant_id)
        html_content = render_mock_danfe_html(doc, config)
        return HTMLResponse(content=html_content)

    raise HTTPException(
        status_code=404,
        detail="DANFE ainda não disponível para este documento.",
    )


# ─── Cron de Reconciliação (Fallback de documentos pendentes) ─────────────────


@cron_router.post("/reconcile", response_model=FiscalReconcileSummaryResponse)
def reconcile_pending_fiscal_documents(
    x_cron_secret: str = Header(default="", alias="X-Cron-Secret"),
    db: Session = Depends(get_db),
):
    expected = (settings.FISCAL_CRON_SECRET or "").strip()
    if expected and not hmac.compare_digest(x_cron_secret, expected):
        raise HTTPException(status_code=401, detail="Unauthorized cron secret.")
    return FiscalService().reconcile_pending_documents(db)
