from __future__ import annotations

from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, Request, Query, HTTPException
from sqlalchemy.orm import Session

from app.config.database import get_db
from app.modules.appointments.service import AppointmentService
from app.modules.auth.dependencies import get_current_tenant, require_active_subscription
from app.modules.cash_register.service import CashRegisterService
from app.modules.client_packages.service import ClientPackageService
from app.modules.clients.service import ClientService
from app.modules.commissions.schemas import AssignEmployeeRequest
from app.modules.daycare.service import DaycareService
from app.modules.packages.service import PackageService
from app.modules.pets.service import PetService
from app.modules.products.service import ProductService
from app.modules.tenant_services.service import ServiceService
from .schemas import (
    SaleCreate,
    SaleResponse,
    POSStartupResponse,
    POSClientDetailsResponse,
    ComandaSaveRequest,
    ComandaResponse,
    PaginatedComandasResponse,
    SaleCancelRequest,
    SaleItemCancelRequest,
)
from .service import SalesService

router = APIRouter(prefix="/sales", tags=["PDV / Vendas"], dependencies=[Depends(get_current_tenant)])

@router.get("/pos-startup", response_model=POSStartupResponse)
def get_pos_startup(request: Request, db: Session = Depends(get_db)):
    tenant_id = request.state.tenant_user.tenant_id
    sales_service = SalesService()
    cash_service = CashRegisterService()
    
    registers = cash_service.list_registers(db, tenant_id, include_inactive=False)
    cash_status = cash_service.get_current_status(db, tenant_id)
    
    return POSStartupResponse(
        products=ProductService().list_products(db, tenant_id),
        services=ServiceService().list(db, tenant_id),
        packages=PackageService().list_packages(db, tenant_id),
        daycare_packages=DaycareService().list_packages(db, tenant_id),
        clients=ClientService().list_clients(db, tenant_id),
        appointments=AppointmentService().list_open_invoices(db, tenant_id).get("items", []),
        pets=PetService().list_pets(db, tenant_id),
        open_comandas=sales_service.list_open_comandas(db, tenant_id).get("items", []),
        cash_registers=registers,
        cash_status=cash_status,
    )

@router.get("/pos-client/{client_id}", response_model=POSClientDetailsResponse)
def get_pos_client_details(client_id: int, request: Request, db: Session = Depends(get_db)):
    tenant_id = request.state.tenant_user.tenant_id
    sales_service = SalesService()
    client_comanda = sales_service.get_client_open_comanda(db, tenant_id, client_id)
    
    return POSClientDetailsResponse(
        client_pets=PetService().list_pets_by_client(db, tenant_id, client_id, include_photos=False),
        client_packages=ClientPackageService().list_by_client(
            db, tenant_id, client_id, active_only=True, include_usages=False
        ),
        client_appointments=AppointmentService().list_by_client(
            db, tenant_id, client_id, limit=20, only_active_or_recent=True
        ),
        open_comandas=[client_comanda] if client_comanda else [],
    )


# ── Comandas ────────────────────────────────────────────────────────────

@router.post("/comandas", response_model=ComandaResponse, dependencies=[Depends(require_active_subscription)])
def save_comanda(data: ComandaSaveRequest, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    user_id = getattr(request.state.tenant_user, "user_id", None)
    return service.save_open_comanda(db, tenant_id, data, user_id=user_id)


@router.get("/comandas/open", response_model=PaginatedComandasResponse)
def list_open_comandas(
    request: Request,
    db: Session = Depends(get_db),
    search: Optional[str] = Query(None),
    limit: int = 100,
    offset: int = 0,
):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.list_open_comandas(db, tenant_id, search=search, limit=limit, offset=offset)


@router.get("/comandas/client/{client_id}", response_model=Optional[ComandaResponse])
def get_client_open_comanda(client_id: int, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.get_client_open_comanda(db, tenant_id, client_id)


@router.get("/comandas/{comanda_id}", response_model=ComandaResponse)
def get_comanda(comanda_id: int, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.get_comanda(db, tenant_id, comanda_id)


@router.delete("/comandas/{comanda_id}", dependencies=[Depends(require_active_subscription)])
def delete_comanda(comanda_id: int, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    user_id = getattr(request.state.tenant_user, "user_id", None)
    return service.delete_comanda(db, tenant_id, comanda_id, user_id=user_id)


# ── Vendas / Sales ──────────────────────────────────────────────────────

@router.post("/", response_model=SaleResponse, dependencies=[Depends(require_active_subscription)])
def create_sale(data: SaleCreate, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.create_sale(db, tenant_id, data)


@router.get("/", response_model=List[SaleResponse])
def list_sales(
    request: Request,
    db: Session = Depends(get_db),
    skip: int = 0,
    limit: int = 500,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    client_id: Optional[int] = Query(None),
):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.list_sales(db, tenant_id, skip, limit, start_date=start_date, end_date=end_date, client_id=client_id)


@router.get("/{sale_id}", response_model=SaleResponse)
def get_sale(sale_id: int, request: Request, db: Session = Depends(get_db)):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.get_sale(db, tenant_id, sale_id)


@router.post("/{sale_id}/cancel", response_model=SaleResponse, dependencies=[Depends(require_active_subscription)])
def cancel_sale(
    sale_id: int,
    request: Request,
    data: Optional[SaleCancelRequest] = None,
    db: Session = Depends(get_db),
):
    tenant_user = getattr(request.state, "tenant_user", None)
    user = getattr(request.state, "user", None)
    role = getattr(tenant_user, "role", None) or getattr(user, "role", None)
    if role not in ("owner", "admin"):
        raise HTTPException(
            status_code=403,
            detail="Apenas proprietários ou administradores podem cancelar vendas."
        )
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    user_id = getattr(tenant_user, "user_id", None) or getattr(user, "id", None)
    reason = data.reason if data else None
    return service.cancel_sale(db, tenant_id, sale_id, reason=reason, user_id=user_id)


@router.post("/{sale_id}/items/{item_id}/cancel", response_model=SaleResponse, dependencies=[Depends(require_active_subscription)])
def cancel_sale_item(
    sale_id: int,
    item_id: int,
    request: Request,
    data: Optional[SaleItemCancelRequest] = None,
    db: Session = Depends(get_db),
):
    tenant_user = getattr(request.state, "tenant_user", None)
    user = getattr(request.state, "user", None)
    role = getattr(tenant_user, "role", None) or getattr(user, "role", None)
    if role not in ("owner", "admin"):
        raise HTTPException(
            status_code=403,
            detail="Apenas proprietários ou administradores podem cancelar ou devolver itens de venda."
        )
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    user_id = getattr(tenant_user, "user_id", None) or getattr(user, "id", None)
    reason = data.reason if data else None
    return service.cancel_sale_item(db, tenant_id, sale_id, item_id, reason=reason, user_id=user_id)


@router.patch("/{sale_id}/items/{item_id}/employee", response_model=SaleResponse, dependencies=[Depends(require_active_subscription)])
def assign_employee_to_item(
    sale_id: int,
    item_id: int,
    data: AssignEmployeeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    service = SalesService()
    tenant_id = request.state.tenant_user.tenant_id
    return service.assign_employee_to_item(db, tenant_id, sale_id, item_id, data.employee_id)
