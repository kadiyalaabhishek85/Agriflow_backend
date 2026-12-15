from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest

from app.core.security import hash_password
from app.models.enums import UserRole, UserStatus
from app.models.user import User
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def _setup_grain_sale_context(client, db_session, *, grain_type: str = "Cotton"):
    admin = User(
        name="Yield Amount Admin",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("AdminPass123"),
        role=UserRole.SUPER_ADMIN,
        status=UserStatus.ACTIVE,
    )
    manager = User(
        name="Yield Amount Manager",
        phone=f"8{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("ManagerPass123"),
        role=UserRole.MANAGER,
        status=UserStatus.ACTIVE,
    )
    db_session.add_all([admin, manager])
    await db_session.commit()

    admin_headers = auth_headers(admin)
    manager_headers = auth_headers(manager)

    farmer_phone = f"7{uuid.uuid4().int % 10**9:09d}"
    farmer_resp = await client.post(
        "/api/v1/farmers",
        headers=admin_headers,
        json={
            "name": "Yield Test Farmer",
            "phone": farmer_phone,
            "password": "FarmerPassword123",
            "address": "Main Village",
            "acres_of_land": 5.0,
            "crop_address": "South Plot",
        },
    )
    assert farmer_resp.status_code == 201, farmer_resp.text

    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"phone": farmer_phone, "password": "FarmerPassword123"},
    )
    assert login_resp.status_code == 200, login_resp.text
    farmer_headers = {"Authorization": f"Bearer {login_resp.json()['data']['access_token']}"}

    rate_resp = await client.post(
        "/api/v1/market-rates",
        headers=admin_headers,
        json={
            "crop_type": grain_type,
            "grade": "B",
            "price_per_kg": 300.0,
            "effective_date": date.today().isoformat(),
        },
    )
    assert rate_resp.status_code == 201, rate_resp.text

    wh_resp = await client.post(
        "/api/v1/warehouses",
        headers=admin_headers,
        json={
            "name": f"Yield Hub {uuid.uuid4().hex[:6]}",
            "address": "Market Yard",
            "total_capacity_kg": 50000.0,
            "manager_id": str(manager.id),
        },
    )
    assert wh_resp.status_code == 201, wh_resp.text
    wh_id = wh_resp.json()["data"]["id"]

    sale_resp = await client.post(
        "/api/v1/grain-sales",
        headers=farmer_headers,
        json={"grain_type": grain_type, "grade": "B", "raw_material_kg": 5000.0},
    )
    assert sale_resp.status_code == 201, sale_resp.text
    sale_id = sale_resp.json()["data"]["id"]

    slot_date = date.today() + timedelta(days=2)
    slot_resp = await client.post(
        "/api/v1/warehouse-slots",
        headers=manager_headers,
        json={
            "warehouse_id": wh_id,
            "slot_date": slot_date.isoformat(),
            "start_time": "09:00:00",
            "end_time": "12:00:00",
            "capacity_kg": 10000.0,
        },
    )
    assert slot_resp.status_code == 201, slot_resp.text
    slot_id = slot_resp.json()["data"]["id"]

    booking_resp = await client.post(
        "/api/v1/bookings",
        headers=farmer_headers,
        json={
            "warehouse_id": wh_id,
            "warehouse_slot_id": slot_id,
            "booking_date": slot_date.isoformat(),
            "delivery_address": "Main Village",
            "grain_type": grain_type,
            "quantity_kg": 5000.0,
            "grain_sale_id": sale_id,
        },
    )
    assert booking_resp.status_code == 201, booking_resp.text
    booking_id = booking_resp.json()["data"]["id"]

    return admin_headers, manager_headers, sale_id, booking_id


async def test_yield_update_preserves_market_rate_and_supports_amount_override(
    client, db_session
):
    admin_headers, _, sale_id, _ = await _setup_grain_sale_context(
        client, db_session, grain_type="Cotton"
    )

    # 1. Default update without price_per_kg / total_amount uses active market rate (300/kg)
    default_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/yield",
        headers=admin_headers,
        json={"good_material_kg": 3000.0, "wastage_kg": 2000.0},
    )
    assert default_resp.status_code == 200, default_resp.text
    default_data = default_resp.json()["data"]
    assert Decimal(str(default_data["price_per_kg"])) == Decimal("300.00")
    assert Decimal(str(default_data["total_amount"])) == Decimal("900000.00")

    # 2. Override rate per kg -> computes total_amount = good_material_kg * price_per_kg
    rate_override_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/yield",
        headers=admin_headers,
        json={
            "good_material_kg": 3200.0,
            "wastage_kg": 1800.0,
            "price_per_kg": 310.0,
        },
    )
    assert rate_override_resp.status_code == 200, rate_override_resp.text
    rate_data = rate_override_resp.json()["data"]
    assert Decimal(str(rate_data["price_per_kg"])) == Decimal("310.00")
    assert Decimal(str(rate_data["total_amount"])) == Decimal("992000.00")

    # 3. Override total_amount directly -> keeps exact total_amount and derives price_per_kg
    amount_override_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/yield",
        headers=admin_headers,
        json={
            "good_material_kg": 3000.0,
            "wastage_kg": 2000.0,
            "total_amount": 915000.0,
        },
    )
    assert amount_override_resp.status_code == 200, amount_override_resp.text
    amount_data = amount_override_resp.json()["data"]
    assert Decimal(str(amount_data["total_amount"])) == Decimal("915000.00")
    assert Decimal(str(amount_data["price_per_kg"])) == Decimal("305.00")


async def test_review_approve_accepts_optional_rate_and_total_amount_override(
    client, db_session
):
    admin_headers, _, sale_id, booking_id = await _setup_grain_sale_context(
        client, db_session, grain_type="Maize"
    )

    rev_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/review",
        headers=admin_headers,
        json={
            "booking_slot_id": booking_id,
            "good_quantity_kg": 4000.0,
            "bad_quantity_kg": 1000.0,
            "approve": True,
            "price_per_kg": 285.0,
            "total_amount": 1145000.0,
        },
    )
    assert rev_resp.status_code == 200, rev_resp.text
    rev_data = rev_resp.json()["data"]
    assert rev_data["status"] == "approved"
    assert Decimal(str(rev_data["price_per_kg"])) == Decimal("285.00")
    assert Decimal(str(rev_data["total_amount"])) == Decimal("1145000.00")
