from datetime import datetime
from decimal import Decimal
from typing import Literal, Any

from pydantic import BaseModel, Field, field_validator, model_validator, field_serializer

from app.modules.appointments.schemas import AppointmentResponse
from app.modules.client_packages.schemas import ClientPackageResponse
from app.modules.clients.schemas import ClientResponse
from app.modules.daycare.schemas import DaycarePackageResponse
from app.modules.packages.schemas import Package
from app.modules.pets.schemas import PetResponse
from app.modules.products.schemas import ProductResponse
from app.modules.tenant_services.schemas import ServiceResponse
from app.utils.timezone import to_brazil_datetime

# Sale Items

class SaleItemBase(BaseModel):
    item_type: Literal["product", "service", "package"]
    item_id: int
    name: str
    quantity: float = Field(gt=0)
    unit_price: float = Field(ge=0)
    subtotal: float = Field(ge=0)
    employee_id: int | None = None
    appointment_id: int | None = None
    status: Literal["active", "canceled"] = "active"
    cancel_reason: str | None = None
    canceled_at: datetime | None = None

class SaleItemCreate(SaleItemBase):
    pet_ids: list[int] | None = None
    client_package_id_to_pay: int | None = None
    daycare_package_id: int | None = None
    daycare_start_date: str | None = None
    daycare_weekdays: list[int] | None = None

class SaleItemResponse(SaleItemBase):
    id: int
    sale_id: int
    employee_id: int | None = None
    appointment_id: int | None = None

    class Config:
        from_attributes = True

class SaleCancelRequest(BaseModel):
    reason: str | None = None

class SaleItemCancelRequest(BaseModel):
    reason: str | None = None

# Nested helpers
class PetBrief(BaseModel):
    id: int
    name: str
    is_deceased: bool = False

    class Config:
        from_attributes = True

class ClientBrief(BaseModel):
    id: int
    name: str
    phone: str | None = None
    pets: list[PetBrief] = []

    @field_validator("pets", mode="before")
    @classmethod
    def filter_deceased(cls, v):
        if isinstance(v, list):
            return [p for p in v if not getattr(p, "is_deceased", False)]
        return v

    class Config:
        from_attributes = True

class ServiceBrief(BaseModel):
    id: int
    price_cents: int

    class Config:
        from_attributes = True

class AppointmentItemBrief(BaseModel):
    pet: PetBrief | None = None
    services: list[ServiceBrief] = []

    class Config:
        from_attributes = True

class AppointmentBrief(BaseModel):
    id: int
    client: ClientBrief
    items: list[AppointmentItemBrief] = []

    class Config:
        from_attributes = True

# Comanda Items
class ComandaItemBase(BaseModel):
    item_type: Literal["product", "service", "package"]
    item_id: int
    name: str
    quantity: float = Field(default=1.0, gt=0)
    unit_price: float = Field(ge=0)
    subtotal: float = Field(ge=0)
    employee_id: int | None = None
    pet_ids: list[int] | None = None
    client_package_id_to_pay: int | None = None
    appointment_id: int | None = None
    unit: str = "UN"
    appointment_date: datetime | None = None
    daycare_package_id: int | None = None
    daycare_start_date: str | None = None
    daycare_weekdays: list[int] | None = None

class ComandaItemCreate(ComandaItemBase):
    pass

class ComandaItemResponse(ComandaItemBase):
    id: int
    comanda_id: int
    status: str = "active"
    removed_at: datetime | None = None
    removal_reason: str | None = None

    class Config:
        from_attributes = True

    @field_serializer("appointment_date", "removed_at")
    def serialize_dates(self, dt: datetime | None, _info):
        if dt is None:
            return None
        return to_brazil_datetime(dt)

# Comandas
class ComandaSaveRequest(BaseModel):
    comanda_id: int | None = None
    client_id: int
    appointment_id: int | None = None
    items: list[ComandaItemCreate] = []
    discount_amount: float = Field(default=0.0, ge=0)
    notes: str | None = None

class ComandaResponse(BaseModel):
    id: int
    tenant_id: int
    client_id: int
    appointment_id: int | None = None
    status: Literal["open", "completed", "canceled"] = "open"
    total_amount: float = Field(ge=0)
    discount_amount: float = Field(default=0.0, ge=0)
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    items: list[ComandaItemResponse] = []
    client: ClientBrief | None = None

    class Config:
        from_attributes = True

    @model_validator(mode="after")
    def filter_active_items(self) -> "ComandaResponse":
        if self.items is not None:
            had_items = len(self.items) > 0
            self.items = [i for i in self.items if getattr(i, "status", "active") == "active"]
            if had_items:
                active_subtotal = sum((Decimal(str(i.subtotal)) for i in self.items), Decimal("0"))
                discount = Decimal(str(self.discount_amount or 0.0))
                self.total_amount = max(0.0, float(round(active_subtotal - discount, 2)))
        return self

class PaginatedComandasResponse(BaseModel):
    items: list[ComandaResponse]
    total: int

# Sale Payments
class SalePaymentBase(BaseModel):
    payment_method: Literal["pix", "credit_card", "debit_card", "money", "other", "package"]
    amount: float = Field(ge=0)

class SalePaymentCreate(SalePaymentBase):
    pass

class SalePaymentResponse(SalePaymentBase):
    id: int
    sale_id: int

    class Config:
        from_attributes = True


# Sales
class SaleBase(BaseModel):
    client_id: int | None = None
    pet_id: int | None = None
    appointment_id: int | None = None
    comanda_id: int | None = None
    total_amount: float = Field(ge=0)
    discount_amount: float = Field(default=0.0, ge=0)
    payment_method: Literal["pix", "credit_card", "debit_card", "money", "other", "package", "multiple"]
    status: Literal["completed", "canceled"] = "completed"
    cancel_reason: str | None = None
    canceled_at: datetime | None = None

class SaleCreate(SaleBase):
    items: list[SaleItemCreate]
    payments: list[SalePaymentCreate] | None = None
    cash_register_id: int | None = None
    unpaid_remainder: float | None = None

class SaleUpdateStatus(BaseModel):
    status: Literal["canceled"]

class SaleResponse(SaleBase):
    id: int
    tenant_id: int
    created_at: datetime
    items: list[SaleItemResponse] = []
    payments: list[SalePaymentResponse] = []
    client: ClientBrief | None = None
    pet: PetBrief | None = None
    appointment: AppointmentBrief | None = None

    class Config:
        from_attributes = True

# POS Optimization Schemas
class POSStartupResponse(BaseModel):
    products: list[ProductResponse]
    services: list[ServiceResponse]
    packages: list[Package]
    daycare_packages: list[DaycarePackageResponse] = []
    clients: list[ClientResponse]
    appointments: list[AppointmentResponse]
    pets: list[PetResponse]
    open_comandas: list[ComandaResponse] = []
    cash_registers: list[Any] = []
    cash_status: Any | None = None

class POSClientDetailsResponse(BaseModel):
    client_pets: list[PetResponse]
    client_packages: list[ClientPackageResponse]
    client_appointments: list[AppointmentResponse]
    open_comandas: list[ComandaResponse] = []
