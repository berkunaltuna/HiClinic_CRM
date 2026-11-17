from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.website_leads import handle_website_enquiry, validate_website_secret

router = APIRouter(prefix="/webhooks/website", tags=["webhooks"])


@router.post("/enquiry")
async def receive_website_enquiry(
    request: Request,
    db: Session = Depends(get_db),
):
    secret = request.headers.get("X-Webhook-Secret")
    # Check the secret before parsing so an unauthenticated caller learns nothing.
    validate_website_secret(secret)
    try:
        payload = await request.json()
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object payload")

    return handle_website_enquiry(payload=payload, db=db, secret_header=secret)
