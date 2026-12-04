"""
Firebase Cloud Messaging for AgriFlow Android apps (Farmer & Admin).

Pushes are queued on the SQLAlchemy session by notification_service and
only dispatched after the request's transaction commits
(app.core.database.get_db). A push for an event that then rolled back
is discarded so clients never receive alerts for unsaved actions.

Delivery is deduplicated per (event_key, fcm_token), retries transient FCM
errors with bounded backoff, prunes invalid tokens, and never fails or
rolls back the originating request if FCM delivery errors occur.

Credentials come from, in order: FIREBASE_CREDENTIALS_JSON (service-account
JSON string), FIREBASE_CREDENTIALS_PATH, or GOOGLE_APPLICATION_CREDENTIALS.
With none set, push is disabled and in-app notifications keep working.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

SESSION_QUEUE_KEY = "pending_pushes"
MAX_DELIVERY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.5)
PERMANENT_TOKEN_ERROR_TYPES = frozenset({
    "UnregisteredError",
    "SenderIdMismatchError",
    "InvalidArgumentError",
})

_background: set[asyncio.Task] = set()


@dataclass(frozen=True)
class Push:
    user_id: uuid.UUID
    title: str
    body: str
    data: dict[str, str]
    event_key: str | None = None
    channel_id: str = "high_importance_channel"
    data_only: bool = False


def enqueue(db: AsyncSession, push: Push) -> None:
    db.info.setdefault(SESSION_QUEUE_KEY, []).append(push)


def drain(db: AsyncSession) -> list[Push]:
    return db.info.pop(SESSION_QUEUE_KEY, [])


def discard(db: AsyncSession) -> None:
    db.info.pop(SESSION_QUEUE_KEY, None)


def _credential_source() -> dict | str | None:
    raw = settings.FIREBASE_CREDENTIALS_JSON
    if raw and raw.strip():
        raw_str = raw.strip()
        if (raw_str.startswith("'") and raw_str.endswith("'")) or (
            raw_str.startswith('"') and raw_str.endswith('"')
        ):
            raw_str = raw_str[1:-1].strip()
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, dict) and "private_key" in parsed:
                parsed["private_key"] = parsed["private_key"].replace("\\n", "\n")
            return parsed
        except Exception as e:
            logger.error("fcm_credential_json_parse_failed", error=str(e))

    return settings.FIREBASE_CREDENTIALS_PATH or settings.GOOGLE_APPLICATION_CREDENTIALS or None


@lru_cache
def _firebase_app():
    source = _credential_source()
    if source is None:
        logger.warning("fcm_no_credential_source_available")
        return None
    import firebase_admin
    from firebase_admin import credentials

    try:
        return firebase_admin.get_app("agriflow")
    except ValueError:
        pass

    try:
        cred = credentials.Certificate(source)
        return firebase_admin.initialize_app(cred, name="agriflow")
    except Exception as exc:
        logger.error("fcm_app_init_failed", error=str(exc))
        return None


def project_id() -> str | None:
    app = _firebase_app() if is_enabled() else None
    return app.project_id if app else None


def is_enabled() -> bool:
    try:
        app = _firebase_app()
        return app is not None
    except Exception as exc:
        logger.error("fcm_init_failed", error=str(exc))
        return False


def _multicast(messaging, tokens: list[str], push: Push):
    """Build FCM MulticastMessage.

    When `push.data_only` is True (used for AgriFlow Admin notifications that
    need custom native Android notification channels, leaf icon, and the
    'Review request' action button in foreground, background, and terminated
    states), omit the top-level `notification` block so the OS does not post a
    plain duplicate tray banner alongside the custom notification.
    """
    data_dict = {k: str(v) for k, v in push.data.items()}
    data_dict.setdefault("title", push.title)
    data_dict.setdefault("body", push.body)
    if push.data_only:
        return messaging.MulticastMessage(
            tokens=tokens,
            data=data_dict,
            android=messaging.AndroidConfig(priority="high"),
        )
    return messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=push.title, body=push.body),
        data=data_dict,
        android=messaging.AndroidConfig(
            priority="high",
            notification=messaging.AndroidNotification(
                channel_id=push.channel_id or "high_importance_channel",
                priority="high",
                default_sound=True,
                default_vibrate_timings=True,
                click_action="FLUTTER_NOTIFICATION_CLICK",
            ),
        ),
    )


def _dead_tokens(tokens: list[str], response) -> list[str]:
    dead = []
    for token, result in zip(tokens, response.responses, strict=False):
        if not result.success and type(result.exception).__name__ in PERMANENT_TOKEN_ERROR_TYPES:
            dead.append(token)
    return dead


def _send_batch_blocking(
    tokens: list[str], push: Push
) -> tuple[list[str], list[str], dict[str, str]]:
    """Send FCM multicast batch once and classify token outcomes.

    Returns (sent_tokens, invalid_tokens, transient_errors_by_token).
    """
    import warnings

    from firebase_admin import messaging

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="MulticastMessage.tokens is deprecated")
        message = _multicast(messaging, tokens, push)

    response = messaging.send_each_for_multicast(message, app=_firebase_app())
    logger.info(
        "fcm_send_response",
        success_count=response.success_count,
        failure_count=response.failure_count,
        token_count=len(tokens),
        event_type=push.data.get("event_type") or push.data.get("reference_type") or "",
    )

    sent: list[str] = []
    invalid: list[str] = []
    transient: dict[str, str] = {}

    for idx, (token, resp) in enumerate(zip(tokens, response.responses, strict=False)):
        if resp.success:
            sent.append(token)
            continue
        exc = resp.exception
        exc_type = type(exc).__name__
        exc_msg = str(exc)
        logger.warning(
            "fcm_single_token_error",
            index=idx,
            error=exc_msg,
            error_type=exc_type,
        )
        if exc_type in PERMANENT_TOKEN_ERROR_TYPES:
            invalid.append(token)
        else:
            transient[token] = f"{exc_type}: {exc_msg}"

    return sent, invalid, transient


def _send_blocking(tokens: list[str], push: Push) -> list[str]:
    """Returns the tokens FCM reported as permanently invalid."""
    _, invalid, _ = _send_batch_blocking(tokens, push)
    return invalid


def _effective_event_key(push: Push) -> str:
    if push.event_key and push.event_key.strip():
        return push.event_key.strip()
    if push.data.get("event_key"):
        return str(push.data["event_key"])
    ref_type = push.data.get("reference_type") or push.data.get("event_type")
    ref_id = push.data.get("request_id") or push.data.get("reference_id")
    if ref_type and ref_id:
        return f"{ref_type}:{ref_id}"
    if push.data.get("notification_id"):
        return f"notification:{push.data['notification_id']}"
    return f"push:{uuid.uuid4()}"


async def _claim_tokens_for_event(
    db: AsyncSession,
    *,
    push: Push,
    event_key: str,
    event_type: str,
    tokens: list[str],
) -> list[str]:
    """Deduplicate by (event_key, fcm_token) and return eligible tokens."""
    from app.models.user import PushDelivery

    if not tokens:
        return []

    unique_tokens = list(dict.fromkeys(tokens))
    values = [
        {
            "id": uuid.uuid4(),
            "event_key": event_key,
            "event_type": event_type,
            "user_id": push.user_id,
            "fcm_token": token,
            "status": "pending",
            "attempts": 0,
        }
        for token in unique_tokens
    ]
    await db.execute(
        pg_insert(PushDelivery)
        .values(values)
        .on_conflict_do_nothing(index_elements=["event_key", "fcm_token"])
    )

    existing_rows = (
        await db.execute(
            select(PushDelivery).where(
                PushDelivery.event_key == event_key,
                PushDelivery.fcm_token.in_(unique_tokens),
            )
        )
    ).scalars().all()
    by_token = {row.fcm_token: row for row in existing_rows}
    return [
        t
        for t in unique_tokens
        if t in by_token and by_token[t].status not in ("sent", "invalid_token")
    ]


async def _record_attempt_outcomes(
    db: AsyncSession,
    *,
    event_key: str,
    sent: list[str],
    invalid: list[str],
    transient: dict[str, str],
) -> None:
    from app.models.user import FcmDeviceToken, PushDelivery

    affected = set(sent) | set(invalid) | set(transient.keys())
    if not affected:
        return

    rows = (
        await db.execute(
            select(PushDelivery).where(
                PushDelivery.event_key == event_key,
                PushDelivery.fcm_token.in_(affected),
            )
        )
    ).scalars().all()
    for row in rows:
        row.attempts += 1
        if row.fcm_token in sent:
            row.status = "sent"
            row.last_error = None
        elif row.fcm_token in invalid:
            row.status = "invalid_token"
            row.last_error = "Invalid or unregistered FCM token"
        elif row.fcm_token in transient:
            row.status = "failed"
            row.last_error = transient[row.fcm_token][:500]

    if invalid:
        logger.info("fcm_removing_dead_tokens", dead_count=len(invalid))
        await db.execute(delete(FcmDeviceToken).where(FcmDeviceToken.fcm_token.in_(invalid)))
    await db.flush()


async def _deliver_one_push(db: AsyncSession, push: Push) -> None:
    from app.models.user import FcmDeviceToken

    event_key = _effective_event_key(push)
    event_type = push.data.get("event_type") or push.data.get("reference_type") or "generic"

    rows = await db.execute(
        select(FcmDeviceToken.fcm_token).where(FcmDeviceToken.user_id == push.user_id)
    )
    tokens = [r[0] for r in rows.all()]
    logger.info(
        "fcm_dispatch_attempt",
        user_id=str(push.user_id),
        token_count=len(tokens),
        event_key=event_key,
        title=push.title,
    )
    if not tokens:
        return

    pending_tokens = await _claim_tokens_for_event(
        db,
        push=push,
        event_key=event_key,
        event_type=event_type,
        tokens=tokens,
    )
    if not pending_tokens:
        logger.info("fcm_deduplicated_skip", user_id=str(push.user_id), event_key=event_key)
        return

    remaining = list(pending_tokens)
    for attempt in range(MAX_DELIVERY_ATTEMPTS):
        try:
            sent, invalid, transient = await asyncio.to_thread(_send_batch_blocking, remaining, push)
        except Exception as exc:
            sent = []
            invalid = []
            transient = {t: f"{type(exc).__name__}: {exc}" for t in remaining}
            logger.warning(
                "fcm_batch_exception",
                attempt=attempt + 1,
                error=str(exc),
                event_key=event_key,
            )

        await _record_attempt_outcomes(
            db,
            event_key=event_key,
            sent=sent,
            invalid=invalid,
            transient=transient,
        )

        if not transient or attempt + 1 >= MAX_DELIVERY_ATTEMPTS:
            break

        remaining = list(transient.keys())
        delay = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
        if delay > 0:
            await asyncio.sleep(delay)


async def _deliver(pushes: list[Push]) -> None:
    from app.core.database import session_scope

    seen_batch: set[tuple[uuid.UUID, str]] = set()
    try:
        async with session_scope() as db:
            for push in pushes:
                dedup_pair = (push.user_id, _effective_event_key(push))
                if dedup_pair in seen_batch:
                    continue
                seen_batch.add(dedup_pair)
                await _deliver_one_push(db, push)
    except Exception as exc:
        logger.error("fcm_delivery_failed", error=str(exc), count=len(pushes))


def dispatch_after_commit(pushes: list[Push]) -> None:
    """Fire-and-forget: the HTTP response must not wait on Google."""
    if not pushes or not is_enabled():
        return
    task = asyncio.get_running_loop().create_task(_deliver(pushes))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def register_token(
    db: AsyncSession, *, user_id: uuid.UUID, fcm_token: str, device_type: str
) -> None:
    """A token identifies a device, not a user: if another account logs in
    on the same phone, the token is reassigned to the new user."""
    from app.models.user import FcmDeviceToken

    existing = (
        await db.execute(select(FcmDeviceToken).where(FcmDeviceToken.fcm_token == fcm_token))
    ).scalar_one_or_none()
    if existing is None:
        db.add(FcmDeviceToken(user_id=user_id, fcm_token=fcm_token, device_type=device_type))
    else:
        existing.user_id = user_id
        existing.device_type = device_type
    await db.flush()


async def unregister_token(
    db: AsyncSession, *, user_id: uuid.UUID, fcm_token: str | None = None
) -> None:
    from app.models.user import FcmDeviceToken

    stmt = delete(FcmDeviceToken).where(FcmDeviceToken.user_id == user_id)
    if fcm_token:
        stmt = stmt.where(FcmDeviceToken.fcm_token == fcm_token)
    await db.execute(stmt)
    await db.flush()


async def send_test_push(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    channel_id: str = "high_importance_channel",
) -> dict:
    """Diagnostic tool: sends an immediate FCM test push to the user's active device tokens."""
    from app.models.user import FcmDeviceToken

    rows = await db.execute(
        select(FcmDeviceToken.fcm_token, FcmDeviceToken.device_type).where(
            FcmDeviceToken.user_id == user_id
        )
    )
    results = rows.all()
    tokens = [r[0] for r in results]

    if not is_enabled():
        return {
            "status": "disabled",
            "message": "FCM is not enabled (Firebase credentials missing or invalid)",
            "project_id": project_id(),
            "token_count": len(tokens),
        }

    if not tokens:
        return {
            "status": "no_tokens",
            "message": "No registered device tokens found for this user in fcm_device_tokens",
            "project_id": project_id(),
            "token_count": 0,
        }

    push = Push(
        user_id=user_id,
        title="FCM Diagnostic Test",
        body="Real backend-to-device FCM delivery verified successfully.",
        channel_id=channel_id,
        data={
            "notification_id": str(uuid.uuid4()),
            "type": "diagnostic",
            "reference_type": "diagnostic",
            "channel_id": channel_id,
            "route": "/notifications",
            "title": "FCM Diagnostic Test",
            "body": "Real backend-to-device FCM delivery verified successfully.",
        },
    )

    dead = await asyncio.to_thread(_send_blocking, tokens, push)
    if dead:
        await db.execute(delete(FcmDeviceToken).where(FcmDeviceToken.fcm_token.in_(dead)))

    return {
        "status": "sent",
        "project_id": project_id(),
        "token_count": len(tokens),
        "tokens_preview": [f"******{t[-6:]}" if len(t) > 6 else t for t in tokens],
        "dead_tokens_removed": len(dead),
    }
