"""Regression tests for P0 backend workflow fixes."""
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import hash_password
from app.models.crop import Crop, FarmVisit
from app.models.enums import GrainGrade, GrainSaleStatus, UserRole, UserStatus
from app.models.grain import GrainSale
from app.models.ledger import MarketRate
from app.models.user import FarmerProfile, User
from app.services import admin_service, auth_service, crop_service, grain_sale_service
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def test_review_grain_sale_without_booking_slot(db_session, active_farmer, manager):
    db_session.add(
        MarketRate(
            crop_type="Paddy",
            grade=GrainGrade.A,
            price_per_kg=Decimal("24.00"),
            effective_date=date.today(),
            set_by=manager.id,
        )
    )
    sale = GrainSale(
        farmer_id=active_farmer.id,
        grain_type="Paddy",
        grade=GrainGrade.A,
        raw_material_kg=Decimal("500"),
        good_material_kg=Decimal("500"),
        wastage_kg=Decimal("0"),
        status=GrainSaleStatus.PENDING,
    )
    db_session.add(sale)
    await db_session.commit()

    reviewed = await grain_sale_service.review_grain_sale(
        db_session,
        manager=manager,
        sale_id=sale.id,
        booking_slot_id=None,
        good_quantity_kg=Decimal("460"),
        bad_quantity_kg=Decimal("40"),
        rejection_reason=None,
        approve=True,
    )
    await db_session.commit()

    assert reviewed.status == GrainSaleStatus.APPROVED
    assert reviewed.good_material_kg == Decimal("460")
    assert reviewed.wastage_kg == Decimal("40")
    assert reviewed.price_per_kg == Decimal("24.00")
    assert reviewed.total_amount == Decimal("11040.00")


async def test_complete_visit_persists_image_path_and_returns_url(client: AsyncClient, db_session, manager, monkeypatch):
    farmer = User(
        name="Visit Farmer",
        phone="9111122233",
        password_hash=hash_password("testpass123"),
        role=UserRole.FARMER,
        status=UserStatus.ACTIVE,
    )
    db_session.add(farmer)
    await db_session.flush()
    db_session.add(FarmerProfile(user_id=farmer.id, acres_of_land=Decimal("5")))
    crop = Crop(farmer_id=farmer.id, crop_type="Cotton", acres=Decimal("3"), sowing_date=date.today())
    db_session.add(crop)
    await db_session.flush()
    visit = FarmVisit(crop_id=crop.id, farmer_id=farmer.id, visit_month=1, scheduled_date=date.today())
    db_session.add(visit)
    await db_session.commit()

    from app.integrations import storage

    monkeypatch.setattr(storage, "read_url", lambda p: f"https://signed.example/{p}" if p else None)

    resp = await client.patch(
        f"/api/v1/farm-visits/{visit.id}/complete",
        headers=auth_headers(manager),
        json={
            "verified_acres": 3,
            "report": "Healthy cotton bollards inspected",
            "image_path": "farm-visits/v1.jpg",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["report"] == "Healthy cotton bollards inspected"
    assert data["image_path"] == "farm-visits/v1.jpg"
    assert data["image_url"] == "https://signed.example/farm-visits/v1.jpg"


async def test_dashboard_includes_activity_and_crop_distribution(db_session, manager):
    farmer = User(
        name="Chart Farmer",
        phone="9111122244",
        password_hash=hash_password("testpass123"),
        role=UserRole.FARMER,
        status=UserStatus.ACTIVE,
    )
    db_session.add(farmer)
    await db_session.flush()
    db_session.add(FarmerProfile(user_id=farmer.id, acres_of_land=Decimal("10")))
    await crop_service.register_crop(
        db_session,
        farmer=farmer,
        crop_type="Turmeric",
        acres=Decimal("4"),
        sowing_date=date.today(),
    )
    await auth_service.authenticate(db_session, phone=manager.phone, password="testpass123")
    await db_session.commit()

    dash = await admin_service.get_dashboard(db_session)
    assert len(dash["activity_7d"]) == 7
    assert sum(d["logins"] for d in dash["activity_7d"]) >= 1
    assert any(c["crop_type"] == "Turmeric" and c["count"] >= 1 for c in dash["crop_distribution"])


async def test_audit_logs_include_actor_name_and_role(client: AsyncClient, db_session, super_admin):
    await auth_service.authenticate(db_session, phone=super_admin.phone, password="testpass123")
    await db_session.commit()

    resp = await client.get("/api/v1/admin/audit-logs", headers=auth_headers(super_admin))
    assert resp.status_code == 200, resp.text
    rows = resp.json()["data"]
    login_row = next(r for r in rows if r["action"] == "user.login" and r["user_id"] == str(super_admin.id))
    assert login_row["name"] == super_admin.name
    assert login_row["actor_name"] == super_admin.name
    assert login_row["role"] == "super_admin"
    assert login_row["actor_role"] == "super_admin"
