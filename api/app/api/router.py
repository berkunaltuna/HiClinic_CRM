from __future__ import annotations

from fastapi import APIRouter

from app.api import (
    auth,
    customers,
    deals,
    followups,
    interactions,
    templates,
    emails,
    outbound_messages,
    webhooks_twilio,
    webhooks_meta,
    webhooks_make,
    webhooks_google,
    webhooks_website,
    webhooks_whatsapp,
    workflows,
    tags,
    inbox,
    outcomes,
    analytics,
    users,
    audit,
    events,
    event_imports,
    automations,
    photo_requests,
    patient_portal,
    patient_documents,
    care_team,
    scheduling,
    booking_portal,
    pipeline,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(customers.router)
api_router.include_router(deals.router)
api_router.include_router(interactions.router)
api_router.include_router(followups.router)
api_router.include_router(templates.router)

api_router.include_router(emails.router)
api_router.include_router(outbound_messages.router)

# Phase 4B/4C
api_router.include_router(webhooks_twilio.router)
api_router.include_router(webhooks_meta.router)
api_router.include_router(webhooks_make.router)
api_router.include_router(webhooks_google.router)
api_router.include_router(webhooks_website.router)
api_router.include_router(webhooks_whatsapp.router)
api_router.include_router(workflows.router)
api_router.include_router(tags.router)

# Phase 5A/5B
api_router.include_router(inbox.router)
api_router.include_router(outcomes.router)
api_router.include_router(analytics.router)

# Phase 7 users/activity/events
api_router.include_router(users.router)
api_router.include_router(audit.router)
api_router.include_router(events.router)
api_router.include_router(event_imports.router)

# Messaging automations (appointment confirmation, lead follow-up)
api_router.include_router(automations.router)

# Patient photo requests: staff module + patient portal
api_router.include_router(photo_requests.router)
api_router.include_router(patient_portal.router)
api_router.include_router(patient_documents.router)
api_router.include_router(care_team.router)

# Doctor availability and appointment booking: staff + patient booking links
api_router.include_router(scheduling.router)
api_router.include_router(booking_portal.router)
api_router.include_router(pipeline.router)
