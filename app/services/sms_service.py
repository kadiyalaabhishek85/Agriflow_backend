"""Post-commit SMS delivery for opted-in low-seed-stock alerts."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ServiceUnavailableError, ValidationError
from app.core.logging import get_logger
from app.models.enums import UserRole, UserStatus

logger = get_logger(__name__)

LOW_STOCK_THRESHOLD_KG = Decimal("500")
SESSION_QUEUE_KEY = "pending_low_stock_sms"
_background: set[asyncio.Task] = set()


@dataclass(frozen=True)
class LowStockAlert:
    seed_id: uuid.UUID
    seed_name: str
    stock_kg: Decimal


def is_low_stock_transition(previous_stock: Decimal, current_stock: Decimal) -> bool:
    return previous_stock >= LOW_STOCK_THRESHOLD_KG and current_stock < LOW_STOCK_THRESHOLD_KG


def enqueue_low_stock_alert(
    db: AsyncSession, *, seed_id: uuid.UUID, seed_name: str, stock_kg: Decimal
) -> None:
    db.info.setdefault(SESSION_QUEUE_KEY, []).append(
        LowStockAlert(seed_id=seed_id, seed_name=seed_name, stock_kg=stock_kg)
    )


def drain(db: AsyncSession) -> list[LowStockAlert]:
    return db.info.pop(SESSION_QUEUE_KEY, [])


def discard(db: AsyncSession) -> None:
    db.info.pop(SESSION_QUEUE_KEY, None)


def low_stock_alerts_available() -> bool:
    provider = (settings.SMS_PROVIDER or "").strip().lower()
    if provider == "msg91":
        return bool(settings.MSG91_AUTH_KEY and settings.SMS_ALERT_TEMPLATE_ID)
    if provider == "twilio":
        return bool(
            settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN and settings.TWILIO_FROM_NUMBER
        )
    if provider == "webhook":
        return bool(settings.SMS_WEBHOOK_URL)
    return False


def _format_recipient(phone: str, *, include_plus: bool) -> str:
    cleaned = phone.strip().replace(" ", "").replace("-", "")
    if cleaned.startswith("+"):
        return cleaned if include_plus else cleaned.lstrip("+")
    if len(cleaned) == 10 and cleaned.isdigit():
        country_code = settings.MSG91_COUNTRY_CODE
        return f"+{country_code}{cleaned}" if include_plus else f"{country_code}{cleaned}"
    return cleaned


def _format_quantity(stock_kg: Decimal) -> str:
    return format(stock_kg.normalize(), "f")


async def _deliver_alert(*, phone: str, alert: LowStockAlert) -> None:
    if not low_stock_alerts_available():
        raise ServiceUnavailableError("Low-stock SMS delivery is not configured")

    provider = settings.SMS_PROVIDER.strip().lower()
    message = (
        f"AgriFlow low-stock alert: {alert.seed_name} has "
        f"{_format_quantity(alert.stock_kg)} kg remaining. Reorder threshold: 500 kg."
    )
    timeout = settings.SMS_TIMEOUT_SECONDS

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if provider == "msg91":
                response = await client.post(
                    "https://control.msg91.com/api/v5/flow",
                    headers={
                        "authkey": settings.MSG91_AUTH_KEY,
                        "content-type": "application/json",
                        "accept": "application/json",
                    },
                    json={
                        "template_id": settings.SMS_ALERT_TEMPLATE_ID,
                        "sender": settings.MSG91_SENDER_ID,
                        "short_url": "0",
                        "recipients": [
                            {
                                "mobiles": _format_recipient(phone, include_plus=False),
                                "var1": alert.seed_name,
                                "var2": _format_quantity(alert.stock_kg),
                                "var3": "500",
                            }
                        ],
                    },
                )
            elif provider == "twilio":
                response = await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Messages.json",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    data={
                        "To": _format_recipient(phone, include_plus=True),
                        "From": settings.TWILIO_FROM_NUMBER,
                        "Body": message,
                    },
                )
            elif provider == "webhook":
                headers = {"Content-Type": "application/json"}
                if settings.SMS_WEBHOOK_SECRET:
                    headers["Authorization"] = f"Bearer {settings.SMS_WEBHOOK_SECRET}"
                response = await client.post(
                    settings.SMS_WEBHOOK_URL,
                    headers=headers,
                    json={
                        "phone": phone,
                        "message": message,
                        "type": "low_stock",
                        "seed_id": str(alert.seed_id),
                        "seed_name": alert.seed_name,
                        "stock_kg": _format_quantity(alert.stock_kg),
                        "threshold_kg": "500",
                    },
                )
            else:
                raise ValidationError(f"Unsupported SMS_PROVIDER '{settings.SMS_PROVIDER}'")

            if response.status_code >= 400:
                logger.error(
                    "low_stock_sms_provider_rejected",
                    provider=provider,
                    status_code=response.status_code,
                    seed_id=str(alert.seed_id),
                )
                raise ServiceUnavailableError("SMS provider rejected low-stock alert delivery")
    except httpx.HTTPError as exc:
        logger.error(
            "low_stock_sms_delivery_failed",
            provider=provider,
            seed_id=str(alert.seed_id),
            error=str(exc),
        )
        raise ServiceUnavailableError("Unable to deliver low-stock SMS alert") from exc


async def _deliver(alerts: list[LowStockAlert]) -> None:
    from app.core.database import session_scope
    from app.models.user import User

    try:
        async with session_scope() as db:
            recipients = (
                await db.execute(
                    select(User.id, User.phone).where(
                        User.sms_low_stock_alerts_enabled.is_(True),
                        User.status == UserStatus.ACTIVE,
                        User.role.in_([UserRole.MANAGER, UserRole.SUPER_ADMIN]),
                    )
                )
            ).all()

        for alert in alerts:
            for user_id, phone in recipients:
                try:
                    await _deliver_alert(phone=phone, alert=alert)
                    logger.info(
                        "low_stock_sms_delivered",
                        user_id=str(user_id),
                        seed_id=str(alert.seed_id),
                        provider=settings.SMS_PROVIDER,
                    )
                except ServiceUnavailableError as exc:
                    logger.error(
                        "low_stock_sms_delivery_failed",
                        user_id=str(user_id),
                        seed_id=str(alert.seed_id),
                        error=exc.message,
                    )
    except Exception as exc:
        logger.error("low_stock_sms_dispatch_failed", error=str(exc), alert_count=len(alerts))


def dispatch_after_commit(alerts: list[LowStockAlert]) -> None:
    if not alerts:
        return
    task = asyncio.get_running_loop().create_task(_deliver(alerts))
    _background.add(task)
    task.add_done_callback(_background.discard)
