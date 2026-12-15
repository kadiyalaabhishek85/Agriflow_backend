"""Isolated unit tests for stock (seed) purchase notifications & FCM scoping."""
from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import ForbiddenError, InsufficientStockError
from app.models.enums import NotificationType, UserRole, UserStatus
from app.models.ledger import Notification
from app.services import notification_service, purchase_service


class _ScalarResult:
    def __init__(self, scalar=None, all_rows=None, scalars_list=None):
        self._scalar = scalar
        self._all_rows = all_rows or []
        self._scalars_list = scalars_list or []
        self._is_scalars = False

    def scalar_one_or_none(self):
        return self._scalar

    def all(self):
        return self._scalars_list if self._is_scalars else self._all_rows

    def scalars(self):
        self._is_scalars = True
        return self


def test_build_push_spec_for_seed_purchase_has_dedup_key_and_no_pii():
    note_id = uuid.uuid4()
    user_id = uuid.uuid4()
    purchase_id = uuid.uuid4()
    note = Notification(
        id=note_id,
        user_id=user_id,
        title="New stock purchase",
        message="A farmer submitted a stock purchase. Review required. Tap to view.",
        type=NotificationType.INFO,
        reference_type="seed_purchase",
        reference_id=purchase_id,
    )

    spec = notification_service._build_push_spec(
        note=note,
        title=note.title,
        message=note.message,
        type_=NotificationType.INFO,
        reference_type="seed_purchase",
        reference_id=purchase_id,
        is_staff=True,
    )

    assert spec.event_key == f"seed_purchase:{purchase_id}"
    assert spec.channel_id == notification_service.ADMIN_ALERTS_CHANNEL_ID
    assert spec.data["reference_type"] == "seed_purchase"
    assert spec.data["reference_id"] == str(purchase_id)
    assert spec.data["purchase_id"] == str(purchase_id)
    assert spec.data["review_required"] == "true"
    assert spec.data["route"] == "/seed-purchases"
    assert "phone" not in spec.data
    assert "amount" not in spec.data
    assert "account_number" not in spec.data


@pytest.mark.asyncio
async def test_resolve_seed_purchase_recipients_targets_admin_and_assigned_warehouse_manager():
    admin_id = uuid.uuid4()
    assigned_mgr_id = uuid.uuid4()
    warehouse_id = uuid.uuid4()
    farmer_id = uuid.uuid4()

    assigned_mgr = SimpleNamespace(id=assigned_mgr_id, role=UserRole.MANAGER, status=UserStatus.ACTIVE)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _ScalarResult(all_rows=[(admin_id,)]),
            _ScalarResult(scalar=assigned_mgr_id),
            _ScalarResult(scalar=assigned_mgr),
        ]
    )

    recipients = await notification_service.resolve_seed_purchase_recipients(
        db,
        farmer_id=farmer_id,
        warehouse_id=warehouse_id,
        exclude_user_ids=[farmer_id],
    )

    assert recipients == [admin_id, assigned_mgr_id]


@pytest.mark.asyncio
async def test_resolve_seed_purchase_recipients_excludes_unrelated_region_manager(monkeypatch):
    admin_id = uuid.uuid4()
    local_mgr_id = uuid.uuid4()
    other_mgr_id = uuid.uuid4()
    farmer_id = uuid.uuid4()

    local_mgr = SimpleNamespace(id=local_mgr_id, role=UserRole.MANAGER, status=UserStatus.ACTIVE)
    other_mgr = SimpleNamespace(id=other_mgr_id, role=UserRole.MANAGER, status=UserStatus.ACTIVE)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _ScalarResult(all_rows=[(admin_id,)]),
            _ScalarResult(scalars_list=[local_mgr, other_mgr]),
        ]
    )

    async def _fake_region_check(_db, *, actor, farmer_id):
        if actor.id == other_mgr_id:
            raise ForbiddenError("Farmer is outside your assigned region")

    monkeypatch.setattr(
        notification_service.region_scope,
        "ensure_farmer_in_actor_region",
        _fake_region_check,
    )

    recipients = await notification_service.resolve_seed_purchase_recipients(
        db,
        farmer_id=farmer_id,
        warehouse_id=None,
        exclude_user_ids=[farmer_id],
    )

    assert recipients == [admin_id, local_mgr_id]
    assert other_mgr_id not in recipients


@pytest.mark.asyncio
async def test_resolve_seed_purchase_recipients_escalates_when_no_manager_assigned(monkeypatch):
    admin_id = uuid.uuid4()
    farmer_id = uuid.uuid4()

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _ScalarResult(all_rows=[(admin_id,)]),
            _ScalarResult(scalars_list=[]),
        ]
    )
    warn_mock = MagicMock()
    monkeypatch.setattr(notification_service.logger, "warning", warn_mock)

    recipients = await notification_service.resolve_seed_purchase_recipients(
        db,
        farmer_id=farmer_id,
        warehouse_id=None,
    )

    assert recipients == [admin_id]
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "seed_purchase_no_assigned_manager"


@pytest.mark.asyncio
async def test_idempotent_retry_emits_no_duplicate_notifications(monkeypatch):
    farmer = SimpleNamespace(id=uuid.uuid4(), name="Test Farmer")
    seed_id = uuid.uuid4()
    existing_order = SimpleNamespace(id=uuid.uuid4())

    req_hash = purchase_service._build_purchase_request_hash(
        seed_id=seed_id,
        quantity_kg=Decimal("10"),
        warehouse_id=None,
        payment_method="upi",
        upi_id="test@upi",
        grade=None,
        pickup_date=None,
    )
    existing_record = SimpleNamespace(
        operation="seed_purchase",
        request_hash=req_hash,
        response_data={"order_id": str(existing_order.id)},
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _ScalarResult(),  # pg_advisory_xact_lock
            _ScalarResult(scalar=existing_record),  # existing IdempotencyRecord
        ]
    )
    db.get = AsyncMock(return_value=existing_order)

    notify_mock = AsyncMock()
    monkeypatch.setattr(
        purchase_service.notification_service,
        "notify_seed_purchase_reviewers",
        notify_mock,
    )

    order, _ = await purchase_service.purchase_seeds_idempotent(
        db,
        farmer=farmer,
        seed_id=seed_id,
        quantity_kg=Decimal("10"),
        warehouse_id=None,
        payment_method="upi",
        upi_id="test@upi",
        idempotency_key="retry-key-1",
    )

    assert order is existing_order
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_purchase_emits_zero_notifications(monkeypatch):
    farmer = SimpleNamespace(id=uuid.uuid4(), name="Test Farmer")
    seed = SimpleNamespace(
        id=uuid.uuid4(),
        name="Cotton",
        is_active=True,
        max_order_quantity_kg=None,
        price_per_kg=Decimal("50"),
        stock_kg=Decimal("2"),
        warehouse_id=None,
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _ScalarResult(scalar=seed),
            _ScalarResult(scalars_list=[]),
        ]
    )

    notify_mock = AsyncMock()
    monkeypatch.setattr(
        purchase_service.notification_service,
        "notify_seed_purchase_reviewers",
        notify_mock,
    )

    with pytest.raises(InsufficientStockError):
        await purchase_service.purchase_seeds(
            db,
            farmer=farmer,
            seed_id=seed.id,
            quantity_kg=Decimal("10"),
            warehouse_id=None,
            payment_method="upi",
            upi_id="test@upi",
        )

    notify_mock.assert_not_awaited()
