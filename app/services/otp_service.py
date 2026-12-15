"""
Redis-backed OTP issuance and verification.

Replaces the legacy in-memory `server/utils/otp.js` Map, which could not
work on the serverless deployment targets the frontend is configured for
(Netlify Functions / Vercel) because each invocation got a fresh process,
and which returned the generated OTP in the HTTP response body.

Codes are stored only as a salted SHA-256 hash, expire after
OTP_TTL_SECONDS, and are invalidated after OTP_MAX_ATTEMPTS failures so a
6-digit code cannot be brute-forced within its lifetime.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

import httpx

from app.core.config import settings
from app.core.exceptions import AppError, ValidationError
from app.core.logging import get_logger
from app.core.redis import get_redis, is_available, mark_unavailable

logger = get_logger(__name__)

# Development-only process fallback when local Redis is unavailable.
# Production always fails closed with HTTP 503 so multi-worker state never splits.
_dev_otp_fallback: dict[str, tuple[str, int, float]] = {}

OTP_TTL_SECONDS = 600
OTP_MAX_ATTEMPTS = 5
OTP_DIGITS = 6

PURPOSE_REGISTRATION = "registration"
PURPOSE_PASSWORD_RESET = "password_reset"
VALID_PURPOSES = frozenset({PURPOSE_REGISTRATION, PURPOSE_PASSWORD_RESET})


def _key(purpose: str, phone: str) -> str:
    return f"otp:{purpose}:{phone}"


def _hash(code: str, phone: str) -> str:
    return hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        f"{phone}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _generate_code() -> str:
    return f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"


async def issue(*, phone: str, purpose: str) -> str | None:
    if purpose not in VALID_PURPOSES:
        raise ValidationError(f"Unknown OTP purpose: {purpose}")

    code = _generate_code()
    key = _key(purpose, phone)
    hashed = _hash(code, phone)

    stored_in_redis = False
    if is_available():
        try:
            redis = get_redis()
            await redis.delete(key)
            await redis.hset(key, mapping={"hash": hashed, "attempts": "0"})
            await redis.expire(key, OTP_TTL_SECONDS)
            stored_in_redis = True
        except Exception as exc:
            mark_unavailable()
            logger.warning("otp_redis_issue_failed", error=str(exc), env=settings.ENVIRONMENT)

    if not stored_in_redis:
        if settings.ENVIRONMENT == "production":
            raise AppError("OTP service is temporarily unavailable. Please try again shortly.")
        _dev_otp_fallback[key] = (hashed, 0, time.monotonic() + OTP_TTL_SECONDS)

    await deliver(phone=phone, code=code, purpose=purpose)
    return code if settings.OTP_ECHO_IN_RESPONSE else None


def _format_recipient(phone: str, *, include_plus: bool) -> str:
    cleaned = phone.strip().replace(" ", "").replace("-", "")
    if cleaned.startswith("+"):
        return cleaned if include_plus else cleaned.lstrip("+")
    if len(cleaned) == 10 and cleaned.isdigit():
        return f"+{settings.MSG91_COUNTRY_CODE}{cleaned}" if include_plus else f"{settings.MSG91_COUNTRY_CODE}{cleaned}"
    return cleaned


async def deliver(*, phone: str, code: str, purpose: str) -> None:
    """Delivery adapter.

    Dispatches OTP via configured SMS gateway (`msg91`, `twilio`, `webhook`).
    When unconfigured (`SMS_PROVIDER=""`), development logs the code while
    production fails closed instead of silently dropping OTPs.
    """
    provider = (settings.SMS_PROVIDER or "").strip().lower()
    if not provider:
        if settings.ENVIRONMENT == "production":
            raise ValidationError(
                "No SMS provider is configured — set SMS_PROVIDER before enabling OTP flows in production"
            )
        logger.info("otp_issued", phone=phone, purpose=purpose, code=code)
        return

    timeout = settings.SMS_TIMEOUT_SECONDS
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if provider == "msg91":
                if not settings.MSG91_AUTH_KEY or not settings.MSG91_TEMPLATE_ID:
                    raise ValidationError("MSG91 SMS provider is missing credentials")
                resp = await client.post(
                    "https://control.msg91.com/api/v5/flow",
                    headers={
                        "authkey": settings.MSG91_AUTH_KEY,
                        "content-type": "application/json",
                        "accept": "application/json",
                    },
                    json={
                        "template_id": settings.MSG91_TEMPLATE_ID,
                        "sender": settings.MSG91_SENDER_ID,
                        "short_url": "0",
                        "recipients": [
                            {
                                "mobiles": _format_recipient(phone, include_plus=False),
                                "var1": code,
                                "otp": code,
                                "purpose": purpose,
                            }
                        ],
                    },
                )
            elif provider == "twilio":
                if not (settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN and settings.TWILIO_FROM_NUMBER):
                    raise ValidationError("Twilio SMS provider is missing credentials")
                resp = await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Messages.json",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    data={
                        "To": _format_recipient(phone, include_plus=True),
                        "From": settings.TWILIO_FROM_NUMBER,
                        "Body": f"Your Sri Siva Sai Seeds verification code is {code}. Valid for 10 minutes.",
                    },
                )
            elif provider == "webhook":
                if not settings.SMS_WEBHOOK_URL:
                    raise ValidationError("Webhook SMS provider is missing SMS_WEBHOOK_URL")
                headers = {"Content-Type": "application/json"}
                if settings.SMS_WEBHOOK_SECRET:
                    headers["Authorization"] = f"Bearer {settings.SMS_WEBHOOK_SECRET}"
                resp = await client.post(
                    settings.SMS_WEBHOOK_URL,
                    headers=headers,
                    json={
                        "phone": phone,
                        "code": code,
                        "purpose": purpose,
                        "ttl_seconds": OTP_TTL_SECONDS,
                    },
                )
            else:
                raise ValidationError(f"Unsupported SMS provider '{settings.SMS_PROVIDER}'")

            if resp.status_code >= 400:
                logger.warning("otp_sms_provider_error", provider=provider, status_code=resp.status_code)
                raise ValidationError(f"SMS provider rejected OTP delivery (HTTP {resp.status_code})")
    except httpx.HTTPError as exc:
        logger.warning("otp_sms_delivery_failed", provider=provider, error=str(exc))
        raise ValidationError("Unable to deliver OTP via SMS provider") from exc

    logger.info("otp_delivered", phone=phone, purpose=purpose, provider=provider)


async def verify(*, phone: str, code: str, purpose: str, consume: bool = True) -> bool:
    key = _key(purpose, phone)

    if is_available():
        try:
            redis = get_redis()
            stored = await redis.hgetall(key)
            if not stored:
                return False

            attempts = int(stored.get("attempts", "0"))
            if attempts >= OTP_MAX_ATTEMPTS:
                await redis.delete(key)
                return False

            if not hmac.compare_digest(stored.get("hash", ""), _hash(code, phone)):
                await redis.hincrby(key, "attempts", 1)
                return False

            if consume:
                await redis.delete(key)
            return True
        except Exception as exc:
            mark_unavailable()
            logger.warning("otp_redis_verify_failed", error=str(exc), env=settings.ENVIRONMENT)

    if settings.ENVIRONMENT == "production":
        raise AppError("OTP verification service is temporarily unavailable. Please try again shortly.")

    entry = _dev_otp_fallback.get(key)
    if not entry:
        return False
    stored_hash, attempts, expires_at = entry
    if time.monotonic() > expires_at or attempts >= OTP_MAX_ATTEMPTS:
        _dev_otp_fallback.pop(key, None)
        return False
    if not hmac.compare_digest(stored_hash, _hash(code, phone)):
        _dev_otp_fallback[key] = (stored_hash, attempts + 1, expires_at)
        return False
    if consume:
        _dev_otp_fallback.pop(key, None)
    return True


async def require_valid(*, phone: str, code: str, purpose: str, consume: bool = True) -> None:
    if not await verify(phone=phone, code=code, purpose=purpose, consume=consume):
        raise ValidationError("The OTP is invalid or has expired")
