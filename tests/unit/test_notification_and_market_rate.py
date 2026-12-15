import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.core.exceptions import NotFoundError
from app.core.security import hash_password
from app.models.enums import GrainGrade, UserRole, UserStatus
from app.models.user import User
from app.schemas.common import PageParams
from app.services import market_rate_service, notification_read_service, notification_service
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def test_mark_read_rejects_other_users_notification(db_session, active_farmer, super_admin):
    note = await notification_service.notify_user(
        db_session, user_id=super_admin.id, title="Admin only", message="hi"
    )
    await db_session.commit()

    with pytest.raises(NotFoundError):
        await notification_read_service.mark_read(db_session, user_id=active_farmer.id, notification_id=note.id)


async def test_mark_all_read_only_affects_calling_user(db_session, active_farmer, super_admin):
    await notification_service.notify_user(db_session, user_id=active_farmer.id, title="A", message="a")
    await notification_service.notify_user(db_session, user_id=active_farmer.id, title="B", message="b")
    await notification_service.notify_user(db_session, user_id=super_admin.id, title="C", message="c")
    await db_session.commit()

    count = await notification_read_service.mark_all_read(db_session, user_id=active_farmer.id)
    assert count == 2

    admin_notes, _ = await notification_read_service.list_for_user(
        db_session, user_id=super_admin.id, params=PageParams(page=1, page_size=20)
    )
    assert all(not n.is_read for n in admin_notes if n.title == "C")


async def test_unread_count_endpoint_is_authenticated_and_user_scoped(
    client, db_session, active_farmer, super_admin
):
    admin_headers = auth_headers(super_admin)
    farmer_headers = auth_headers(active_farmer)

    before_admin = (
        await client.get("/api/v1/notifications/unread-count", headers=admin_headers)
    ).json()["data"]["unread_count"]
    before_farmer = (
        await client.get("/api/v1/notifications/unread-count", headers=farmer_headers)
    ).json()["data"]["unread_count"]

    note = await notification_service.notify_user(
        db_session, user_id=super_admin.id, title="Unread count test", message="test"
    )
    await db_session.commit()

    admin_count = await client.get(
        "/api/v1/notifications/unread-count", headers=admin_headers
    )
    farmer_count = await client.get(
        "/api/v1/notifications/unread-count", headers=farmer_headers
    )
    assert admin_count.status_code == 200
    assert admin_count.json()["data"]["unread_count"] == before_admin + 1
    assert farmer_count.json()["data"]["unread_count"] == before_farmer

    marked = await client.patch(
        f"/api/v1/notifications/{note.id}/read", headers=admin_headers
    )
    assert marked.status_code == 200
    after_read = await client.get(
        "/api/v1/notifications/unread-count", headers=admin_headers
    )
    assert after_read.json()["data"]["unread_count"] == before_admin


async def test_notify_roles_excludes_inactive_staff(db_session, manager):
    inactive_manager = User(
        name="Inactive notification recipient",
        phone=f"4{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("testpass123"),
        role=UserRole.MANAGER,
        status=UserStatus.SUSPENDED,
    )
    db_session.add(inactive_manager)
    await db_session.commit()

    notes = await notification_service.notify_roles(
        db_session,
        roles=[UserRole.MANAGER],
        title="Manager action",
        message="A manager action occurred",
    )
    await db_session.commit()

    recipient_ids = {note.user_id for note in notes}
    assert manager.id in recipient_ids
    assert inactive_manager.id not in recipient_ids


async def test_market_rate_latest_per_crop_grade(db_session, super_admin):
    # Unique crop_type avoids collision with rates committed by other
    # tests in the same session (tests commit real rows — see conftest;
    # `date.today()`-dated rates from other test files would otherwise
    # outrank this test's fixed 2026 dates for a shared crop_type).
    crop_type = "TestCropForMarketRate"
    await market_rate_service.set_rate(
        db_session, admin=super_admin, crop_type=crop_type, grade=GrainGrade.A,
        price_per_kg=Decimal("20.00"), effective_date=date(2026, 1, 1),
    )
    await market_rate_service.set_rate(
        db_session, admin=super_admin, crop_type=crop_type, grade=GrainGrade.A,
        price_per_kg=Decimal("25.00"), effective_date=date(2026, 6, 1),
    )
    await db_session.commit()

    rates = await market_rate_service.list_current_rates(db_session)
    rice_a = [r for r in rates if r.crop_type == crop_type and r.grade == GrainGrade.A]
    assert len(rice_a) == 1
    assert rice_a[0].price_per_kg == Decimal("25.00"), "Must return the latest effective rate, not the oldest"
