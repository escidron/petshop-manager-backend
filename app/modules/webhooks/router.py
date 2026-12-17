from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.config.database import get_db
from app.modules.fiscal.exceptions import FiscalError
from app.modules.fiscal.service import FiscalService
from app.modules.subscriptions.service import handle_webhook_event

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/pagarme")
async def pagarme_webhook(
    request: Request,
    x_hub_signature: str = Header(default="", alias="x-hub-signature"),
):
    """
    Recebe eventos do Pagar.me. Usa o corpo raw (bytes) para validar a assinatura HMAC.
    IMPORTANTE: Este endpoint NÃO deve ter middleware que consuma o body antes.
    """
    payload = await request.body()
    handle_webhook_event(payload, x_hub_signature)
    return {"status": "ok"}


@router.post("/focus-nfe")
async def focus_nfe_webhook(
    request: Request,
    x_webhook_secret: str = Header(default="", alias="X-Webhook-Secret"),
    db: Session = Depends(get_db),
):
    """
    Recebe atualizações assíncronas de NFC-e enviadas pela Focus NFe.
    """
    payload = await request.json()
    try:
        return FiscalService().handle_focus_webhook(
            db,
            payload,
            provided_secret=x_webhook_secret,
        )
    except FiscalError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message)
