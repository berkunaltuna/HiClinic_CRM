"""Patient booking links (no patient account), modelled on the photo portal links.

- The link token is 256 bits of randomness; only its SHA-256 is stored.
- Links are patient-specific, expire, and can be revoked; booking does not consume them, so
  the patient can come back to see, move or cancel their own booking until expiry.
- Opening a link exchanges it for a short-lived session JWT signed with a key derived for
  this portal only and carrying its own audience, so it can never be used as a staff token or
  a photo-portal token, and is bound to exactly one invitation. Every call re-checks the link.
- Failed exchanges are rate-limited per client IP.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import BookingInvitation
from app.db.session import get_db
from app.services.photo_portal_auth import FailedAttemptLimiter, hash_token
from app.services.scheduling import now_utc

TOKEN_PREFIX = "bk_"
_TOKEN_RE = re.compile(r"^bk_[A-Za-z0-9_-]{43}$")
AUDIENCE = "hiclinic-patient-booking"
TOKEN_TYPE = "booking_portal"

failed_attempts = FailedAttemptLimiter()


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def is_well_formed(token: str) -> bool:
    return bool(_TOKEN_RE.match(token or ""))


def _key() -> bytes:
    return hmac.new(settings.jwt_secret_key.encode("utf-8"), b"patient-booking-portal:v1", hashlib.sha256).digest()


def invitation_state(inv: BookingInvitation, at: datetime | None = None) -> str:
    at = at or now_utc()
    if inv.revoked_at is not None:
        return "revoked"
    if inv.expires_at <= at:
        return "expired"
    return "active"


def create_session_token(inv: BookingInvitation) -> tuple[str, datetime]:
    now = now_utc()
    exp = min(now + timedelta(minutes=settings.booking_portal_session_minutes), inv.expires_at)
    payload = {
        "typ": TOKEN_TYPE,
        "aud": AUDIENCE,
        "sub": str(inv.id),
        "cid": str(inv.customer_id),
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, _key(), algorithm="HS256"), exp


_bearer = HTTPBearer(auto_error=False)
INVALID = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="This booking link has expired or is no longer valid")


def get_invitation(creds: HTTPAuthorizationCredentials | None = Depends(_bearer), db: Session = Depends(get_db)) -> BookingInvitation:
    """Resolve a booking session to exactly one invitation; re-checks it on every call."""
    if creds is None:
        raise INVALID
    try:
        payload = jwt.decode(
            creds.credentials,
            _key(),
            algorithms=["HS256"],
            audience=AUDIENCE,
            options={"require": ["exp", "aud", "sub", "cid", "typ"]},
        )
        if payload.get("typ") != TOKEN_TYPE:
            raise ValueError("wrong token type")
        inv_id, customer_id = UUID(payload["sub"]), UUID(payload["cid"])
    except Exception:
        raise INVALID
    inv = db.get(BookingInvitation, inv_id)
    if inv is None or inv.customer_id != customer_id or invitation_state(inv) != "active":
        raise INVALID
    return inv


def find_by_token(db: Session, token: str) -> BookingInvitation | None:
    return db.query(BookingInvitation).filter(BookingInvitation.token_hash == hash_token(token)).with_for_update().first()
