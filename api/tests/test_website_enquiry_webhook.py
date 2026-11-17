from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy as sa

from app.core.config import settings
from app.db.models import Customer, Deal, DealStatus, FacebookLeadEvent, Interaction, User

URL = "/webhooks/website/enquiry"
SECRET = "web-secret-123"
HEADERS = {"X-Webhook-Secret": SECRET}


@pytest.fixture(autouse=True)
def website_settings():
    saved = (
        settings.website_lead_webhook_secret,
        settings.share_customers_across_users,
        settings.facebook_default_owner_user_id,
    )
    settings.website_lead_webhook_secret = SECRET
    settings.share_customers_across_users = True
    settings.facebook_default_owner_user_id = None
    try:
        yield
    finally:
        (
            settings.website_lead_webhook_secret,
            settings.share_customers_across_users,
            settings.facebook_default_owner_user_id,
        ) = saved


def _uid() -> str:
    return uuid.uuid4().hex[:8].upper()


def _payload(**overrides):
    u = _uid()
    payload = {
        "reference": f"HC-{u}",
        "created_at": "2026-11-10T14:30:00.000Z",
        "form": "consultation",
        "locale": "de",
        "name": "Grace Hopper",
        "email": f"grace.{u.lower()}@example.com",
        "phone": f"+44 7700 {int(u, 16) % 1000000:06d}",
        "country": "United Kingdom",
        "treatment": "hair-transplant",
        "message": "Interested in FUE, about 3000 grafts.",
        "page": "/hair-transplant-turkey/",
        "marketing_consent": True,
        "consent_version": "2026-09-03",
        "photo_links": ["https://healthclinicturkiye.com/api/enquiry/photo?key=enquiries/x/1.jpg&exp=1&sig=abc"],
        "needs_check": False,
    }
    payload.update(overrides)
    return payload


def _counts(db):
    db.expire_all()
    return (
        db.query(Customer).count(),
        db.query(Deal).count(),
        db.query(Interaction).count(),
        db.query(FacebookLeadEvent).count(),
    )


def test_enquiry_creates_customer_deal_and_interaction(client, db, token):
    payload = _payload()
    r = client.post(URL, json=payload, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["deduped"] is False

    customer = db.query(Customer).filter(Customer.email == payload["email"]).one()
    assert customer.name == "Grace Hopper"
    assert customer.phone == "+" + "".join(ch for ch in payload["phone"] if ch.isdigit())
    assert customer.language == "de"
    assert customer.stage == "new"
    assert (customer.lead_source, customer.form_name) == ("website", "consultation")
    assert customer.created_at.isoformat().startswith("2026-11-10T14:30")
    tags = set(customer.tag_names)
    assert {"website", "website_enquiry", "new_lead", "Hair Transplant", "country:United Kingdom", "form:consultation"} <= tags
    assert "needs_check" not in tags

    deal = db.query(Deal).filter(Deal.customer_id == customer.id).one()
    assert deal.treatment_interest == "Hair Transplant"
    assert deal.status == DealStatus.open

    event = db.query(FacebookLeadEvent).filter(FacebookLeadEvent.leadgen_id == f"website:{payload['reference']}").one()
    assert event.source == "website"
    interaction = db.query(Interaction).filter(Interaction.provider_message_id == event.leadgen_id).one()
    assert interaction.subject == f"Website enquiry {payload['reference']}"
    summary = json.loads(interaction.content)
    assert summary["message"] == payload["message"]
    assert summary["page"] == "/hair-transplant-turkey/"
    assert summary["marketing_consent"] is True
    assert summary["photo_links"] == payload["photo_links"]


def test_replay_is_deduped(client, db, token):
    payload = _payload()
    assert client.post(URL, json=payload, headers=HEADERS).json()["deduped"] is False
    before = _counts(db)
    r = client.post(URL, json=payload, headers=HEADERS)
    assert r.status_code == 200 and r.json()["deduped"] is True
    assert _counts(db) == before


def test_bad_or_missing_secret_creates_nothing(client, db, token):
    before = _counts(db)
    assert client.post(URL, json=_payload()).status_code == 403
    assert client.post(URL, json=_payload(), headers={"X-Webhook-Secret": "nope"}).status_code == 403
    settings.website_lead_webhook_secret = None
    assert client.post(URL, json=_payload(), headers=HEADERS).status_code == 503
    assert _counts(db) == before


def test_validation(client, db, token):
    before = _counts(db)
    assert client.post(URL, json=_payload(reference=""), headers=HEADERS).status_code == 400
    assert client.post(URL, json=_payload(email="", phone=""), headers=HEADERS).status_code == 400
    assert _counts(db) == before


def test_phone_only_quick_form_and_needs_check(client, db, token):
    payload = _payload(email="", phone=f"07700 {uuid.uuid4().int % 1000000:06d}", form="london-breast-preserve-2026-v2-quick",
                       locale="xx", needs_check=True, check_reason="no turnstile token", treatment="")
    r = client.post(URL, json=payload, headers=HEADERS)
    assert r.status_code == 200, r.text
    customer = db.get(Customer, uuid.UUID(r.json()["customer_id"]))
    assert customer.email is None
    assert customer.language == "en"  # unknown locale falls back
    assert {"needs_check", "form:london-breast-preserve-2026-v2-quick"} <= set(customer.tag_names)


def test_existing_customer_keeps_attribution(client, db, token):
    owner = User(email=f"owner-{_uid()}@example.com", password_hash="x")
    db.add(owner)
    db.flush()
    payload = _payload()
    existing = Customer(owner_user_id=owner.id, name="Original", email=payload["email"],
                        stage="booked", lead_source="google", campaign_id="g-camp")
    db.add(existing)
    db.commit()

    r = client.post(URL, json=payload, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["customer_id"] == str(existing.id)
    db.expire_all()
    customer = db.get(Customer, existing.id)
    assert (customer.name, customer.stage, customer.lead_source, customer.campaign_id) == (
        "Original", "booked", "google", "g-camp")
    assert customer.form_name is None
    assert "website" in customer.tag_names and "new_lead" not in customer.tag_names
    assert db.query(Customer).filter(sa.func.lower(Customer.email) == payload["email"]).count() == 1
