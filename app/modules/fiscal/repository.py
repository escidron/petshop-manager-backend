from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session, selectinload

from app.config.settings import settings
from app.modules.fiscal.models import (
    FiscalDocument,
    FiscalEventLog,
    TenantFiscalConfig,
)
from app.modules.products.models import Product
from app.modules.sales.models import Sale
from app.modules.tenants.models import Tenant
from app.utils.timezone import get_date_range_bounds_brazil


class FiscalRepository:
    def get_tenant(self, db: Session, tenant_id: int) -> Tenant | None:
        return db.query(Tenant).filter(Tenant.id == tenant_id).first()

    def get_config(self, db: Session, tenant_id: int) -> TenantFiscalConfig | None:
        return (
            db.query(TenantFiscalConfig)
            .filter(TenantFiscalConfig.tenant_id == tenant_id)
            .first()
        )

    def get_or_create_config(self, db: Session, tenant_id: int) -> TenantFiscalConfig:
        config = self.get_config(db, tenant_id)
        if config:
            return config

        tenant = self.get_tenant(db, tenant_id)
        env = (
            "producao"
            if (settings.FISCAL_ENVIRONMENT or "").strip().lower() == "producao"
            else "homologacao"
        )
        config = TenantFiscalConfig(
            tenant_id=tenant_id,
            environment=env,
            cnpj=tenant.document if tenant else None,
            razao_social=tenant.name if tenant else None,
            nome_fantasia=tenant.name if tenant else None,
        )
        db.add(config)
        db.flush()
        return config

    def get_sale_for_update(self, db: Session, tenant_id: int, sale_id: int) -> Sale | None:
        return (
            db.query(Sale)
            .options(selectinload(Sale.items), selectinload(Sale.payments), selectinload(Sale.client))
            .filter(Sale.id == sale_id, Sale.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )

    def get_products_by_ids(
        self,
        db: Session,
        tenant_id: int,
        product_ids: list[int],
    ) -> dict[int, Product]:
        if not product_ids:
            return {}
        products = (
            db.query(Product)
            .filter(Product.tenant_id == tenant_id, Product.id.in_(product_ids))
            .all()
        )
        return {p.id: p for p in products}

    def get_active_document_for_sale(
        self,
        db: Session,
        tenant_id: int,
        sale_id: int,
    ) -> FiscalDocument | None:
        return (
            db.query(FiscalDocument)
            .filter(
                FiscalDocument.tenant_id == tenant_id,
                FiscalDocument.sale_id == sale_id,
                FiscalDocument.status.in_(["pending", "processing", "authorized"]),
            )
            .order_by(FiscalDocument.id.desc())
            .first()
        )

    def get_latest_document_for_sale(
        self,
        db: Session,
        tenant_id: int,
        sale_id: int,
    ) -> FiscalDocument | None:
        return (
            db.query(FiscalDocument)
            .filter(
                FiscalDocument.tenant_id == tenant_id,
                FiscalDocument.sale_id == sale_id,
            )
            .order_by(FiscalDocument.id.desc())
            .first()
        )

    def count_documents_for_sale(self, db: Session, tenant_id: int, sale_id: int) -> int:
        return (
            db.query(FiscalDocument)
            .filter(
                FiscalDocument.tenant_id == tenant_id,
                FiscalDocument.sale_id == sale_id,
            )
            .count()
        )

    def get_document(
        self,
        db: Session,
        tenant_id: int,
        document_id: int,
        *,
        with_events: bool = False,
    ) -> FiscalDocument | None:
        query = db.query(FiscalDocument).filter(
            FiscalDocument.id == document_id,
            FiscalDocument.tenant_id == tenant_id,
        )
        if with_events:
            query = query.options(selectinload(FiscalDocument.events))
        return query.first()

    def get_document_by_ref(self, db: Session, ref: str) -> FiscalDocument | None:
        return db.query(FiscalDocument).filter(FiscalDocument.ref == ref).first()

    def list_documents(
        self,
        db: Session,
        tenant_id: int,
        *,
        status: str | None = None,
        sale_id: int | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[list[FiscalDocument], int]:
        query = db.query(FiscalDocument).filter(FiscalDocument.tenant_id == tenant_id)

        if status:
            query = query.filter(FiscalDocument.status == status)
        if sale_id is not None:
            query = query.filter(FiscalDocument.sale_id == sale_id)
        if start_date and end_date:
            start_dt, end_dt = get_date_range_bounds_brazil(start_date, end_date)
            query = query.filter(
                FiscalDocument.created_at >= start_dt,
                FiscalDocument.created_at <= end_dt,
            )
        elif start_date:
            start_dt, _ = get_date_range_bounds_brazil(start_date, start_date)
            query = query.filter(FiscalDocument.created_at >= start_dt)
        elif end_date:
            _, end_dt = get_date_range_bounds_brazil(end_date, end_date)
            query = query.filter(FiscalDocument.created_at <= end_dt)

        total = query.count()
        items = (
            query.order_by(FiscalDocument.created_at.desc(), FiscalDocument.id.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )
        return items, total

    def list_pending_for_reconciliation(
        self,
        db: Session,
        *,
        now_utc: datetime,
        max_attempts: int = 5,
        limit: int = 50,
    ) -> list[FiscalDocument]:
        return (
            db.query(FiscalDocument)
            .filter(
                FiscalDocument.status.in_(["processing", "error"]),
                FiscalDocument.attempt_count <= max_attempts,
                (FiscalDocument.next_retry_at.is_(None)) | (FiscalDocument.next_retry_at <= now_utc),
            )
            .order_by(FiscalDocument.created_at.asc())
            .limit(limit)
            .all()
        )

    def add_event(
        self,
        db: Session,
        *,
        document_id: int,
        tenant_id: int,
        event_type: str,
        details: dict[str, Any] | None = None,
    ) -> FiscalEventLog:
        event = FiscalEventLog(
            fiscal_document_id=document_id,
            tenant_id=tenant_id,
            event_type=event_type,
            details=details,
        )
        db.add(event)
        db.flush()
        return event
