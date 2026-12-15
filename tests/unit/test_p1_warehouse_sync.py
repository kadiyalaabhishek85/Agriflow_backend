from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.enums import BookingStatus, GrainGrade, GrainSaleStatus
from app.models.grain import GrainSale
from app.models.ledger import MarketRate
from app.models.user import User
from app.models.warehouse import BookingSlot, Warehouse, WarehouseInventory, WarehouseSlot


@pytest.mark.asyncio
async def test_inspect_booking_syncs_warehouse_inventory_and_releases_wastage(
    client: AsyncClient, db_session: AsyncSession, active_farmer: User, super_admin: User
):
    wh = Warehouse(
        name="Sync WH 1",
        address="Kurnool",
        total_capacity_kg=Decimal("10000"),
        current_load_kg=Decimal("500"),
        is_active=True,
    )
    db_session.add(wh)
    await db_session.flush()

    slot = WarehouseSlot(
        warehouse_id=wh.id,
        slot_date=date.today() + timedelta(days=1),
        start_time=time(9, 0),
        end_time=time(12, 0),
        capacity_kg=Decimal("5000"),
        booked_kg=Decimal("500"),
        status="active",
    )
    db_session.add(slot)
    db_session.add(
        MarketRate(crop_type="Paddy", grade=GrainGrade.A, price_per_kg=Decimal("25.00"), effective_date=date.today(), set_by=super_admin.id)
    )
    sale = GrainSale(
        farmer_id=active_farmer.id,
        grain_type="Paddy",
        grade=GrainGrade.A,
        raw_material_kg=Decimal("500"),
        status=GrainSaleStatus.PENDING,
    )
    db_session.add(sale)
    await db_session.flush()

    booking = BookingSlot(
        farmer_id=active_farmer.id,
        warehouse_id=wh.id,
        warehouse_slot_id=slot.id,
        grain_sale_id=sale.id,
        booking_date=date.today() + timedelta(days=1),
        delivery_address="Kurnool",
        grain_type="Paddy",
        quantity_kg=Decimal("500"),
        status=BookingStatus.DELIVERED,
    )
    db_session.add(booking)
    await db_session.commit()

    token = create_access_token(
        user_id=super_admin.id, role=super_admin.role.value, status=super_admin.status.value
    )
    res = await client.post(
        f"/api/v1/bookings/{booking.id}/inspect",
        headers={"Authorization": f"Bearer {token}"},
        json={"good_quantity_kg": 460, "bad_quantity_kg": 40, "rejection_reason": "Moisture"},
    )
    assert res.status_code == 201

    refreshed_wh = (
        await db_session.execute(select(Warehouse).where(Warehouse.id == wh.id).execution_options(populate_existing=True))
    ).scalar_one()
    assert Decimal(refreshed_wh.current_load_kg) == Decimal("460")
    inv = (
        await db_session.execute(
            select(WarehouseInventory).where(
                WarehouseInventory.warehouse_id == wh.id, WarehouseInventory.grain_type == "Paddy"
            ).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert Decimal(inv.quantity_kg) == Decimal("460")


@pytest.mark.asyncio
async def test_procure_grain_with_warehouse_updates_inventory(
    client: AsyncClient, db_session: AsyncSession, active_farmer: User, super_admin: User
):
    wh = Warehouse(
        name="Sync WH 2",
        address="Guntur",
        total_capacity_kg=Decimal("1000"),
        current_load_kg=Decimal("0"),
        is_active=True,
    )
    db_session.add(wh)
    db_session.add(
        MarketRate(crop_type="Cotton", grade=GrainGrade.A, price_per_kg=Decimal("60.00"), effective_date=date.today(), set_by=super_admin.id)
    )
    await db_session.commit()

    token = create_access_token(
        user_id=super_admin.id, role=super_admin.role.value, status=super_admin.status.value
    )
    res = await client.post(
        "/api/v1/grain-sales/procure",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "farmer_id": str(active_farmer.id),
            "grain_type": "Cotton",
            "grade": "A",
            "raw_material_kg": 300,
            "good_material_kg": 280,
            "wastage_kg": 20,
            "warehouse_id": str(wh.id),
        },
    )
    assert res.status_code == 201

    refreshed_wh = (
        await db_session.execute(select(Warehouse).where(Warehouse.id == wh.id).execution_options(populate_existing=True))
    ).scalar_one()
    assert Decimal(refreshed_wh.current_load_kg) == Decimal("280")
    inv = (
        await db_session.execute(
            select(WarehouseInventory).where(
                WarehouseInventory.warehouse_id == wh.id, WarehouseInventory.grain_type == "Cotton"
            ).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert Decimal(inv.quantity_kg) == Decimal("280")
