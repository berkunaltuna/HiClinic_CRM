"""Website enquiry ingestion (healthclinicturkiye.com).

Every form on the site posts to the Cloudflare enquiry Worker, which stores the
enquiry in D1 and then forwards it here server-to-server. The Worker treats any
failure as "try again later" and the enquiry is already safe in D1, so our own
misconfiguration (no secret, no owner) surfaces as 5xx, and a replay of the same
reference is acknowledged without creating anything twice.
"""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import FacebookLeadEvent
from app.services.facebook_leads import _coalesce, _get_default_owner, _ingest_graph_style_lead
from app.services.google_ads_leads import _find_google_customer

# Dedup keys share facebook_lead_events.leadgen_id with Meta and Google leads.
DEDUP_PREFIX = "website:"
SUPPORTED_LANGUAGES = {"en", "de", "fr", "es", "it", "tr"}


def validate_website_secret(header_value: str | None) -> None:
    expected = (settings.website_lead_webhook_secret or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="WEBSITE_LEAD_WEBHOOK_SECRET is not configured")
    actual = (header_value or "").strip()
    if not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")


def _humanize(value: Any) -> str | None:
    # The site sends pillar keys such as "hair-transplant"; store them the way
    # the rest of the CRM spells treatments ("Hair Transplant").
    text = _coalesce(value)
    if not text:
        return None
    words = text.replace("-", " ").replace("_", " ").split()
    return " ".join(w if w.isupper() else w.capitalize() for w in words)


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("1", "true", "yes", "on")


def _event(db: Session, dedup_key: str) -> FacebookLeadEvent | None:
    return db.query(FacebookLeadEvent).filter(FacebookLeadEvent.leadgen_id == dedup_key).first()


def _ingest(db: Session, payload: dict[str, Any], reference: str, dedup_key: str) -> None:
    try:
        owner = _get_default_owner(db)
    except HTTPException as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc

    form = _coalesce(payload.get("form")) or "consultation"
    treatment = _humanize(payload.get("treatment"))
    country = _coalesce(payload.get("country"))
    locale = (_coalesce(payload.get("locale")) or "en").lower()[:5]
    needs_check = _truthy(payload.get("needs_check"))

    field_data = [
        {"name": name, "values": [value]}
        for name, value in (
            ("full_name", _coalesce(payload.get("name"))),
            ("email", _coalesce(payload.get("email"))),
            ("phone_number", _coalesce(payload.get("phone"))),
            ("treatment_interest", treatment),
        )
        if value
    ]
    lead = {
        "id": dedup_key,
        "platform": "website",
        "form_id": form,
        "form_name": form,
        "created_time": _coalesce(payload.get("created_at")),
        "field_data": field_data,
    }

    source_tags: tuple[str, ...] = ("website", "website_enquiry")
    if country:
        source_tags += (f"country:{country}"[:80],)
    if needs_check:
        source_tags += ("needs_check",)

    photo_links = [str(link) for link in (payload.get("photo_links") or []) if link][:10]
    summary_extra = {
        "source": "website",
        "reference": reference,
        "form": form,
        "page": _coalesce(payload.get("page")),
        "country": country,
        "locale": locale,
        "message": _coalesce(payload.get("message")),
        "marketing_consent": _truthy(payload.get("marketing_consent")),
        "consent_version": _coalesce(payload.get("consent_version")),
        "photo_links": photo_links,
        "needs_check": needs_check,
        "check_reason": _coalesce(payload.get("check_reason")),
    }

    _ingest_graph_style_lead(
        db,
        lead=lead,
        lead_id=dedup_key,
        owner=owner,
        raw_payload=payload,
        interaction_subject=f"Website enquiry {reference}",
        source_tags=source_tags,
        fallback_name_prefix="Website Lead",
        find_customer=_find_google_customer,
        keep_existing_attribution=True,
        summary_extra=summary_extra,
        event_extra={"source": "website"},
        language=locale if locale in SUPPORTED_LANGUAGES else "en",
    )


def handle_website_enquiry(payload: dict[str, Any], db: Session, secret_header: str | None) -> dict[str, Any]:
    validate_website_secret(secret_header)

    reference = _coalesce(payload.get("reference"))
    if not reference:
        raise HTTPException(status_code=400, detail="reference is required")
    if not (_coalesce(payload.get("name")) and (_coalesce(payload.get("email")) or _coalesce(payload.get("phone")))):
        raise HTTPException(status_code=400, detail="name and an email or phone are required")

    dedup_key = f"{DEDUP_PREFIX}{reference}"
    deduped = _event(db, dedup_key) is not None
    if not deduped:
        try:
            _ingest(db, payload, reference, dedup_key)
        except IntegrityError:
            db.rollback()
            if _event(db, dedup_key) is None:
                raise
            deduped = True
        except Exception:
            db.rollback()
            raise

    event = _event(db, dedup_key)
    return {
        "status": "ok",
        "reference": reference,
        "customer_id": str(event.customer_id) if event and event.customer_id else None,
        "deal_id": str(event.deal_id) if event and event.deal_id else None,
        "deduped": deduped,
    }
