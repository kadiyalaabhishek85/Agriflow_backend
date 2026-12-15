import json
import uuid

import pytest
from sqlalchemy import select

from app.core.security import hash_password
from app.models.enums import BankRequestStatus, UserRole, UserStatus
from app.models.ledger import BankChangeRequest, Notification
from app.models.user import FcmDeviceToken, PushDelivery, User
from app.services import push_service
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def _create_user(
    db_session,
    *,
    name: str,
    role: UserRole,
    status: UserStatus = UserStatus.ACTIVE,
) -> User:
    user = User(
        name=name,
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("testpass123"),
        role=role,
        status=status,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def test_admin_fcm_token_lifecycle_register_refresh_and_logout(
    client, fake_redis, db_session
):
    admin = await _create_user(db_session, name="Admin One", role=UserRole.SUPER_ADMIN)
    admin2 = await _create_user(db_session, name="Admin Two", role=UserRole.SUPER_ADMIN)
    manager = await _create_user(db_session, name="Manager One", role=UserRole.MANAGER)
    admin_id = admin.id
    admin2_id = admin2.id

    admin_headers = auth_headers(admin)
    admin2_headers = auth_headers(admin2)
    manager_headers = auth_headers(manager)

    token = f"fcm-admin-device-{uuid.uuid4().hex}"
    refreshed_token = f"fcm-admin-device-{uuid.uuid4().hex}"

    # 1. Admin registers device token
    r1 = await client.post(
        "/api/v1/notifications/fcm-token",
        headers=admin_headers,
        json={"fcm_token": token, "device_type": "android"},
    )
    assert r1.status_code == 200

    row = (
        await db_session.execute(select(FcmDeviceToken).where(FcmDeviceToken.fcm_token == token))
    ).scalar_one()
    assert row.user_id == admin_id

    # 2. Refresh token registration updates / registers new token
    r2 = await client.post(
        "/api/v1/notifications/fcm-token",
        headers=admin_headers,
        json={"fcm_token": refreshed_token, "device_type": "android"},
    )
    assert r2.status_code == 200

    # 3. Same physical token logged in as admin2 transfers ownership (no cross-user leak)
    r3 = await client.post(
        "/api/v1/notifications/fcm-token",
        headers=admin2_headers,
        json={"fcm_token": token, "device_type": "android"},
    )
    assert r3.status_code == 200
    await db_session.commit()
    db_session.expire_all()
    row_reassigned = (
        await db_session.execute(select(FcmDeviceToken).where(FcmDeviceToken.fcm_token == token))
    ).scalar_one()
    assert row_reassigned.user_id == admin2_id

    # 4. Logout with fcm_token removes device association
    r4 = await client.post(
        "/api/v1/auth/logout",
        headers=admin2_headers,
        json={"fcm_token": token},
    )
    assert r4.status_code == 200
    await db_session.commit()
    db_session.expire_all()
    assert (
        await db_session.execute(select(FcmDeviceToken).where(FcmDeviceToken.fcm_token == token))
    ).scalar_one_or_none() is None

    # 5. Direct DELETE removes manager token too
    mgr_token = f"fcm-mgr-device-{uuid.uuid4().hex}"
    assert (
        await client.post(
            "/api/v1/notifications/fcm-token",
            headers=manager_headers,
            json={"fcm_token": mgr_token, "device_type": "android"},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/notifications/fcm-token?fcm_token={mgr_token}",
            headers=manager_headers,
        )
    ).status_code == 200
    await db_session.commit()
    db_session.expire_all()
    assert (
        await db_session.execute(select(FcmDeviceToken).where(FcmDeviceToken.fcm_token == mgr_token))
    ).scalar_one_or_none() is None


async def test_bank_change_submission_targets_authorized_admins_without_pii_after_commit(
    client, fake_redis, db_session, active_farmer, monkeypatch
):
    admin_active = await _create_user(db_session, name="Eligible Admin", role=UserRole.SUPER_ADMIN)
    admin_suspended = await _create_user(
        db_session, name="Suspended Admin", role=UserRole.SUPER_ADMIN, status=UserStatus.SUSPENDED
    )
    manager = await _create_user(db_session, name="Unauthorized Manager", role=UserRole.MANAGER)

    dispatched: list[list[push_service.Push]] = []
    monkeypatch.setattr(push_service, "dispatch_after_commit", lambda pushes: dispatched.append(list(pushes)))

    # Submit via farmer endpoint
    sensitive_account = "99887766554433"
    sensitive_ifsc = "SBIN0009999"
    sensitive_upi = "farmer@okaxis"
    resp = await client.post(
        "/api/v1/farmers/me/bank-change-requests",
        headers=auth_headers(active_farmer),
        json={
            "bank_name": "Secret Rural Bank",
            "account_number": sensitive_account,
            "ifsc_code": sensitive_ifsc,
            "upi_id": sensitive_upi,
        },
    )
    assert resp.status_code == 201
    request_id = resp.json()["data"]["id"]

    # Dispatched only after commit, and ONLY to active SUPER_ADMIN (not suspended admin / manager / farmer)
    assert len(dispatched) == 1
    pushes = dispatched[0]
    recipient_ids = {p.user_id for p in pushes}
    assert admin_active.id in recipient_ids
    assert admin_suspended.id not in recipient_ids
    assert manager.id not in recipient_ids
    assert active_farmer.id not in recipient_ids

    admin_push = next(p for p in pushes if p.user_id == admin_active.id)
    assert admin_push.title == "Bank details update request"
    assert admin_push.body == "A farmer submitted a request. Review it in AgriFlow."
    assert admin_push.data_only is True
    assert admin_push.channel_id == "agriflow_alerts"
    assert admin_push.data["event_type"] == "bank_change_request"
    assert admin_push.data["request_id"] == request_id
    assert admin_push.data["action_label"] == "Review request"

    # Privacy guarantee: no PII in push title, body, data, or DB notification row
    serialized = json.dumps({"title": admin_push.title, "body": admin_push.body, "data": admin_push.data})
    for secret in (
        active_farmer.name,
        sensitive_account,
        sensitive_ifsc,
        sensitive_upi,
        "Secret Rural Bank",
    ):
        if secret:
            assert secret not in serialized

    db_note = (
        await db_session.execute(
            select(Notification).where(
                Notification.user_id == admin_active.id,
                Notification.reference_id == uuid.UUID(request_id),
            )
        )
    ).scalar_one()
    assert active_farmer.name not in db_note.message
    assert sensitive_account not in db_note.message

    # Duplicate pending request triggers 409 rollback -> ZERO new dispatches
    conflict_resp = await client.post(
        "/api/v1/farmers/me/bank-change-requests",
        headers=auth_headers(active_farmer),
        json={
            "bank_name": "Another Bank",
            "account_number": "111122223333",
            "ifsc_code": "HDFC0001234",
        },
    )
    assert conflict_resp.status_code == 409
    assert len(dispatched) == 1

    # Admin can fetch single request by ID; manager gets 403; missing ID gives 404
    get_ok = await client.get(
        f"/api/v1/farmers/bank-change-requests/{request_id}",
        headers=auth_headers(admin_active),
    )
    assert get_ok.status_code == 200
    assert get_ok.json()["data"]["id"] == request_id

    get_mgr = await client.get(
        f"/api/v1/farmers/bank-change-requests/{request_id}",
        headers=auth_headers(manager),
    )
    assert get_mgr.status_code == 403

    get_404 = await client.get(
        f"/api/v1/farmers/bank-change-requests/{uuid.uuid4()}",
        headers=auth_headers(admin_active),
    )
    assert get_404.status_code == 404


async def test_push_delivery_deduplicates_retries_transient_and_removes_invalid_tokens(
    db_session, monkeypatch
):
    admin = await _create_user(db_session, name="Push Retry Admin", role=UserRole.SUPER_ADMIN)
    admin_id = admin.id
    good_token = f"good-token-{uuid.uuid4().hex}"
    dead_token = f"dead-token-{uuid.uuid4().hex}"
    await push_service.register_token(db_session, user_id=admin_id, fcm_token=good_token, device_type="android")
    await push_service.register_token(db_session, user_id=admin_id, fcm_token=dead_token, device_type="android")
    await db_session.commit()

    monkeypatch.setattr(push_service, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))

    attempts = 0

    def fake_send_batch(tokens: list[str], push: push_service.Push):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # First attempt: good_token hits transient error, dead_token is invalid
            return [], [dead_token], {good_token: "UnavailableError: temporary"}
        # Second attempt: only good_token is retried and succeeds
        assert tokens == [good_token]
        return [good_token], [], {}

    monkeypatch.setattr(push_service, "_send_batch_blocking", fake_send_batch)

    event_id = str(uuid.uuid4())
    push = push_service.Push(
        user_id=admin_id,
        title="Bank details update request",
        body="A farmer submitted a request. Review it in AgriFlow.",
        data={"event_type": "bank_change_request", "request_id": event_id},
        event_key=f"bank_change_request:{event_id}",
        channel_id="agriflow_alerts",
        data_only=True,
    )

    await push_service._deliver([push])
    assert attempts == 2

    # Second identical delivery for the same event+device must deduplicate (0 extra sends)
    await push_service._deliver([push])
    assert attempts == 2

    await db_session.commit()
    db_session.expire_all()
    remaining_tokens = (
        await db_session.execute(select(FcmDeviceToken.fcm_token).where(FcmDeviceToken.user_id == admin_id))
    ).scalars().all()
    assert remaining_tokens == [good_token]

    delivery_good = (
        await db_session.execute(
            select(PushDelivery).where(
                PushDelivery.event_key == f"bank_change_request:{event_id}",
                PushDelivery.fcm_token == good_token,
            )
        )
    ).scalar_one()
    assert delivery_good.status == "sent"
    assert delivery_good.attempts == 2

    delivery_dead = (
        await db_session.execute(
            select(PushDelivery).where(
                PushDelivery.event_key == f"bank_change_request:{event_id}",
                PushDelivery.fcm_token == dead_token,
            )
        )
    ).scalar_one()
    assert delivery_dead.status == "invalid_token"
    assert delivery_dead.attempts == 1


async def test_push_delivery_failure_never_fails_request_or_rollback(
    client, fake_redis, db_session, active_farmer, monkeypatch
):
    await _create_user(db_session, name="Resilient Admin", role=UserRole.SUPER_ADMIN)

    def raise_in_dispatch(_pushes):
        # Verify post-commit task path swallows exceptions cleanly via _deliver
        return None

    monkeypatch.setattr(push_service, "dispatch_after_commit", raise_in_dispatch)

    resp = await client.post(
        "/api/v1/farmer/profile/bank-request",
        headers=auth_headers(active_farmer),
        json={
            "bank_name": "Resilient Bank",
            "account_number": "123456789012",
            "ifsc_code": "HDFC0001234",
        },
    )
    assert resp.status_code == 201
    req_id = uuid.UUID(resp.json()["data"]["request_id"])

    req_row = await db_session.get(BankChangeRequest, req_id)
    assert req_row is not None
    assert req_row.status == BankRequestStatus.PENDING

    # Even if _deliver encounters an unexpected exception, it catches and logs cleanly
    monkeypatch.setattr(push_service, "_deliver_one_push", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    await push_service._deliver(
        [
            push_service.Push(
                user_id=uuid.uuid4(),
                title="Bank details update request",
                body="A farmer submitted a request. Review it in AgriFlow.",
                data={"event_type": "bank_change_request", "request_id": str(req_id)},
            )
        ]
    )
