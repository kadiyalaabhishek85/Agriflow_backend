"""
Regression tests for security hardening, RBAC region scoping, PII encryption/masking,
grain procurement/payment invariants, atomic bulk market rates, and audit redaction.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.exceptions import ConflictError, ForbiddenError, ValidationError
from app.core.security import decrypt_bank_account, encrypt_bank_account, mask_bank_account
from app.integrations import storage
from app.models.enums import (
    BookingStatus,
    GrainGrade,
    PaymentStatus,
    TransactionDirection,
    TransactionReferenceType,
    TransactionStatus,
    UserRole,
    UserStatus,
)
from app.models.grain import CropInspection
from app.models.ledger import Transaction
from app.models.seed import Seed, SeedPurchase
from app.models.user import FarmerProfile, StaffProfile, User
from app.models.warehouse import BookingSlot, Warehouse, WarehouseInventory
from app.services import (
    audit_service,
    auth_service,
    farmer_service,
    grain_sale_service,
    ledger_service,
    market_rate_service,
)
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def _make_region_manager(db_session, region: str) -> User:
    from app.core.security import hash_password

    mgr = User(
        name=f"Mgr {region}",
        phone=f"7{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("testpass123"),
        role=UserRole.MANAGER,
        status=UserStatus.ACTIVE,
    )
    db_session.add(mgr)
    await db_session.flush()
    db_session.add(StaffProfile(user_id=mgr.id, assigned_region=region))
    await db_session.commit()
    return mgr


async def _make_region_farmer(db_session, district: str) -> User:
    from app.core.security import hash_password

    farmer = User(
        name=f"Farmer {district}",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("testpass123"),
        role=UserRole.FARMER,
        status=UserStatus.ACTIVE,
    )
    db_session.add(farmer)
    await db_session.flush()
    db_session.add(FarmerProfile(user_id=farmer.id, district=district, state="AP"))
    await db_session.commit()
    return farmer


async def test_bank_account_encryption_and_masking_in_api(client, db_session, active_farmer, super_admin):
    raw_acct = "98765432109876"
    enc = encrypt_bank_account(raw_acct)
    assert enc.startswith("enc:9876:")
    assert raw_acct not in enc
    assert decrypt_bank_account(enc) == raw_acct
    assert mask_bank_account(enc) == "XXXX-9876"

    req = await farmer_service.request_bank_change(
        db_session,
        farmer=active_farmer,
        bank_name="SBI",
        account_number=raw_acct,
        ifsc_code="SBIN0001234",
        upi_id="farmer@sbi",
    )
    await farmer_service.review_bank_change(
        db_session, reviewer=super_admin, request_id=req.id, approve=True, admin_notes="ok"
    )
    await db_session.commit()

    # Normal profile endpoint must return masked account_number
    resp = await client.get(f"/api/v1/farmers/{active_farmer.id}", headers=auth_headers(super_admin))
    assert resp.status_code == 200
    assert resp.json()["data"]["farmer_profile"]["account_number"] == "XXXX-9876"

    # Explicit reveal endpoint returns decrypted account_number for super_admin
    reveal = await client.get(
        f"/api/v1/farmers/{active_farmer.id}/bank-details", headers=auth_headers(super_admin)
    )
    assert reveal.status_code == 200
    assert reveal.json()["data"]["account_number"] == raw_acct


async def test_suspended_user_cannot_rotate_refresh_token(db_session, active_farmer):
    _, refresh_tok, _ = await auth_service.issue_token_pair(db_session, user=active_farmer)
    await db_session.commit()

    active_farmer.status = UserStatus.SUSPENDED
    await db_session.commit()

    with pytest.raises(ForbiddenError, match="not active"):
        await auth_service.rotate_refresh_token(db_session, refresh_token=refresh_tok)


async def test_cross_region_manager_blocked_on_grain_and_ledger(db_session, super_admin):
    mgr_guntur = await _make_region_manager(db_session, "Guntur")
    farmer_kurnool = await _make_region_farmer(db_session, "Kurnool")

    sale = await grain_sale_service.create_grain_sale(
        db_session,
        farmer=farmer_kurnool,
        grain_type="RegionCrop",
        grade=GrainGrade.A,
        raw_material_kg=Decimal("100"),
        crop_id=None,
    )
    await db_session.commit()

    with pytest.raises(ForbiddenError, match="outside your assigned region"):
        await grain_sale_service.review_grain_sale(
            db_session,
            manager=mgr_guntur,
            sale_id=sale.id,
            booking_slot_id=None,
            good_quantity_kg=Decimal("90"),
            bad_quantity_kg=Decimal("10"),
            rejection_reason=None,
            approve=True,
        )

    with pytest.raises(ForbiddenError, match="outside your assigned region"):
        await ledger_service.create_manual_transaction(
            db_session,
            actor=mgr_guntur,
            farmer_id=farmer_kurnool.id,
            amount=Decimal("100.00"),
            direction=TransactionDirection.DEBIT,
        )


async def test_review_grain_sale_booking_ownership_and_no_duplicate_inspection_and_rollback(
    db_session, active_farmer, super_admin
):
    other_farmer = await _make_region_farmer(db_session, "Nellore")
    crop_type = f"Crop_{uuid.uuid4().hex[:6]}"
    await market_rate_service.set_rate(
        db_session,
        admin=super_admin,
        crop_type=crop_type,
        grade=GrainGrade.A,
        price_per_kg=Decimal("30.00"),
        effective_date=date.today(),
    )

    wh = Warehouse(name="Regression WH", address="Addr", total_capacity_kg=Decimal("5000"))
    db_session.add(wh)
    await db_session.flush()

    sale = await grain_sale_service.create_grain_sale(
        db_session,
        farmer=active_farmer,
        grain_type=crop_type,
        grade=GrainGrade.A,
        raw_material_kg=Decimal("100"),
        crop_id=None,
    )
    other_booking = BookingSlot(
        farmer_id=other_farmer.id,
        warehouse_id=wh.id,
        booking_date=date.today() + timedelta(days=1),
        delivery_address="addr",
        grain_type=crop_type,
        quantity_kg=Decimal("100"),
        status=BookingStatus.DELIVERED,
    )
    own_booking = BookingSlot(
        farmer_id=active_farmer.id,
        warehouse_id=wh.id,
        grain_type=crop_type,
        booking_date=date.today() + timedelta(days=1),
        delivery_address="addr",
        quantity_kg=Decimal("100"),
        status=BookingStatus.DELIVERED,
        grain_sale_id=sale.id,
    )
    db_session.add_all([other_booking, own_booking])
    await db_session.commit()

    # Cross-farmer booking reference must be rejected
    with pytest.raises(ValidationError, match="does not belong to this farmer"):
        await grain_sale_service.review_grain_sale(
            db_session,
            manager=super_admin,
            sale_id=sale.id,
            booking_slot_id=other_booking.id,
            good_quantity_kg=Decimal("90"),
            bad_quantity_kg=Decimal("10"),
            rejection_reason=None,
            approve=True,
        )

    # Inspect booking first -> RECEIVED + 90kg in WarehouseInventory + 1 CropInspection
    await grain_sale_service.inspect_booking(
        db_session,
        inspector=super_admin,
        booking_id=own_booking.id,
        good_quantity_kg=Decimal("90"),
        bad_quantity_kg=Decimal("10"),
        rejection_reason=None,
        notes="Initial",
    )
    await db_session.commit()

    # Reject in review -> must NOT insert duplicate CropInspection and MUST roll back WarehouseInventory
    await grain_sale_service.review_grain_sale(
        db_session,
        manager=super_admin,
        sale_id=sale.id,
        booking_slot_id=own_booking.id,
        good_quantity_kg=Decimal("90"),
        bad_quantity_kg=Decimal("10"),
        rejection_reason="Contaminated",
        approve=False,
    )
    await db_session.commit()

    insp_count = (
        await db_session.execute(
            select(func.count()).select_from(CropInspection).where(CropInspection.booking_slot_id == own_booking.id)
        )
    ).scalar_one()
    assert insp_count == 1

    inv = (
        await db_session.execute(
            select(WarehouseInventory).where(
                WarehouseInventory.warehouse_id == wh.id, WarehouseInventory.grain_type == crop_type
            )
        )
    ).scalar_one()
    assert inv.quantity_kg == Decimal("0")


async def test_atomic_bulk_market_rate_and_conflict_guard(db_session, super_admin):
    crop_type = f"BulkCrop_{uuid.uuid4().hex[:6]}"
    d = date.today()
    rates = await market_rate_service.set_rates_bulk(
        db_session,
        admin=super_admin,
        items=[
            {"crop_type": crop_type, "grade": GrainGrade.A, "price_per_kg": Decimal("40"), "effective_date": d},
            {"crop_type": crop_type, "grade": GrainGrade.B, "price_per_kg": Decimal("35"), "effective_date": d},
        ],
    )
    assert len(rates) == 2

    with pytest.raises(ConflictError, match="Duplicate rate in bulk payload"):
        await market_rate_service.set_rates_bulk(
            db_session,
            admin=super_admin,
            items=[
                {"crop_type": crop_type, "grade": GrainGrade.A, "price_per_kg": Decimal("41"), "effective_date": d},
                {"crop_type": crop_type, "grade": GrainGrade.A, "price_per_kg": Decimal("42"), "effective_date": d},
            ],
        )


async def test_mark_transaction_paid_releases_seed_on_hold(db_session, active_farmer, super_admin):
    seed = Seed(
        name=f"HoldSeed_{uuid.uuid4().hex[:6]}",
        price_per_kg=Decimal("100.00"),
        stock_kg=Decimal("50"),
        on_hold_kg=Decimal("10"),
    )
    db_session.add(seed)
    await db_session.flush()

    purchase = SeedPurchase(
        farmer_id=active_farmer.id,
        seed_id=seed.id,
        quantity_kg=Decimal("10"),
        price_per_kg=Decimal("100.00"),
        total_amount=Decimal("1000.00"),
        payment_status=PaymentStatus.PENDING,
        invoice_number=f"INV-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(purchase)
    await db_session.flush()

    txn = Transaction(
        reference_type=TransactionReferenceType.SEED_PURCHASE,
        reference_id=purchase.id,
        farmer_id=active_farmer.id,
        amount=Decimal("1000.00"),
        direction=TransactionDirection.DEBIT,
        status=TransactionStatus.PENDING,
    )
    db_session.add(txn)
    await db_session.commit()

    await ledger_service.mark_transaction_paid(
        db_session, actor=super_admin, transaction_id=txn.id, description="Settled"
    )
    await db_session.commit()
    await db_session.refresh(seed)
    await db_session.refresh(purchase)

    assert purchase.payment_status == PaymentStatus.PAID
    assert seed.on_hold_kg == Decimal("0")


async def test_audit_service_redacts_sensitive_keys(db_session, super_admin):
    entry = await audit_service.record(
        db_session,
        actor_id=super_admin.id,
        action="test.redact",
        entity_type="user",
        entity_id=super_admin.id,
        new_value={"account_number": "1234567890", "aadhaar_number": "123412341234", "safe": "ok"},
    )
    assert entry.new_value["account_number"] == "[REDACTED]"
    assert entry.new_value["aadhaar_number"] == "[REDACTED]"
    assert entry.new_value["safe"] == "ok"


async def test_upload_magic_bytes_validation_rejects_spoofed_content():
    with pytest.raises(ValidationError, match="do not match"):
        await storage.upload_bytes(
            bucket_key="documents",
            file_name="evil.jpg",
            content_type="image/jpeg",
            data=b"<script>alert(1)</script>",
        )
