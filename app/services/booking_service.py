"""
Warehouse & Booking service (Master Plan Module 7 — the highest
concurrency-risk module in the system).

`create_booking` ports the verified lock -> check -> create -> increment
-> notify sequence from the legacy `create_booking_slot` RPC (Master Plan
§8/§9). The `SELECT ... FOR UPDATE` on the warehouse_slot row is what
prevents two farmers from both booking the last unit of capacity in the
race described in Master Plan §9/§39 — do not remove it, and do not
replace it with an optimistic check-then-write, which re-opens exactly
that race.

Unit handling: 1 QTL = 100 KG, centralized here (Master Plan §21) rather
than recomputed ad hoc per endpoint, which is what caused the confirmed
production bug fixed in
20260714060000_fix_booking_notification_quintals.sql (Master Plan §1.4).
"""
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    CapacityExceededError,
    ConflictError,
    ForbiddenError,
    InvalidStateTransitionError,
    NotFoundError,
    ValidationError,
)
from app.models.enums import BookingStatus, NotificationType, UserRole
from app.models.user import User
from app.models.warehouse import BookingSlot, Warehouse, WarehouseInventory, WarehouseSlot
from app.schemas.common import PageParams
from app.services import audit_service, notification_service, region_scope

KG_PER_QUINTAL = Decimal("100")


def kg_to_quintal(kg: Decimal) -> Decimal:
    return (kg / KG_PER_QUINTAL).quantize(Decimal("0.01"))


# Valid booking state transitions (Master Plan §23). Any transition not
# listed here is rejected with a 422, never silently allowed.
_VALID_TRANSITIONS: dict[BookingStatus, set[BookingStatus]] = {
    BookingStatus.PENDING: {BookingStatus.CONFIRMED, BookingStatus.CANCELLED},
    BookingStatus.CONFIRMED: {BookingStatus.DELIVERED, BookingStatus.COMPLETED, BookingStatus.CANCELLED},
    BookingStatus.DELIVERED: {BookingStatus.INSPECTED, BookingStatus.CANCELLED},
    BookingStatus.INSPECTED: {BookingStatus.COMPLETED},
    BookingStatus.COMPLETED: set(),
    BookingStatus.CANCELLED: set(),
}

CAPACITY_RELEASING_STATUSES = {BookingStatus.CANCELLED}
BOOKABLE_SLOT_STATUSES: set[str] = {"active", "open"}


async def list_warehouses(db: AsyncSession, *, include_inactive: bool = False) -> list[Warehouse]:
    stmt = select(Warehouse)
    if not include_inactive:
        stmt = stmt.where(Warehouse.is_active.is_(True))
    result = await db.execute(stmt.order_by(Warehouse.is_active.desc(), Warehouse.name))
    return list(result.scalars().all())


async def list_slots(db: AsyncSession, *, warehouse_id: uuid.UUID) -> list[WarehouseSlot]:
    result = await db.execute(
        select(WarehouseSlot)
        .where(WarehouseSlot.warehouse_id == warehouse_id, WarehouseSlot.status.in_(BOOKABLE_SLOT_STATUSES))
        .order_by(WarehouseSlot.slot_date, WarehouseSlot.start_time)
    )
    return list(result.scalars().all())


async def create_booking(
    db: AsyncSession,
    *,
    farmer: User,
    warehouse_id: uuid.UUID,
    warehouse_slot_id: uuid.UUID | None = None,
    booking_date,
    delivery_address: str,
    grain_type: str,
    quantity_kg: Decimal,
    grain_sale_id: uuid.UUID | None,
    vehicle_number: str | None = None,
    notes: str | None,
) -> BookingSlot:
    if isinstance(booking_date, str):
        booking_date = date.fromisoformat(booking_date)
    today = date.today()
    if booking_date < today:
        raise ValidationError(
            f"booking_date cannot be in the past (got {booking_date}, today is {today})",
            details={"booking_date": str(booking_date), "today": str(today)},
        )

    if quantity_kg <= Decimal("0"):
        raise ValidationError("quantity_kg must be greater than zero")

    if grain_sale_id is not None:
        from app.models.grain import GrainSale

        owned_sale = (
            await db.execute(
                select(GrainSale.id).where(
                    GrainSale.id == grain_sale_id,
                    GrainSale.farmer_id == farmer.id,
                )
            )
        ).scalar_one_or_none()
        if owned_sale is None:
            raise NotFoundError("Grain sale not found")

    # 1. Lock the warehouse row — critical section for concurrency.
    wh_res = await db.execute(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update()
    )
    warehouse = wh_res.scalar_one_or_none()
    if warehouse is None:
        raise NotFoundError("Warehouse not found")

    if not warehouse.is_active:
        raise ConflictError(
            f"Warehouse '{warehouse.name}' is currently inactive and cannot accept bookings",
            details={"warehouse_id": str(warehouse_id), "is_active": False},
        )

    wh_avail = max(Decimal("0"), Decimal(warehouse.total_capacity_kg) - Decimal(warehouse.current_load_kg or 0))
    if quantity_kg > wh_avail or wh_avail <= Decimal("0"):
        raise CapacityExceededError(
            f"Warehouse overall capacity exceeded. Only {wh_avail} kg available in warehouse.",
            details={"total_capacity_kg": str(warehouse.total_capacity_kg), "current_load_kg": str(warehouse.current_load_kg), "requested_kg": str(quantity_kg)},
        )

    # 2. Resolve optional manager time slot row if provided
    slot: WarehouseSlot | None = None
    if warehouse_slot_id is not None:
        result = await db.execute(
            select(WarehouseSlot).where(WarehouseSlot.id == warehouse_slot_id).with_for_update()
        )
        slot = result.scalar_one_or_none()
        if slot is None or slot.warehouse_id != warehouse_id:
            raise NotFoundError("Warehouse slot not found")
        if slot.status not in BOOKABLE_SLOT_STATUSES:
            raise ConflictError("This slot is no longer accepting bookings")

        if slot.slot_date < today:
            raise ConflictError("This slot is in the past and can no longer be booked")
        if booking_date != slot.slot_date:
            raise ValidationError(
                "booking_date must match the selected slot's date",
                details={"slot_date": str(slot.slot_date), "booking_date": str(booking_date)},
            )

        # Check explicit slot booking limit and capacity
        if slot.current_booking_count >= slot.max_bookings:
            raise CapacityExceededError(
                "This time slot has reached its booking limit — please choose another slot",
                details={"max_bookings": slot.max_bookings},
            )
        remaining = Decimal(slot.capacity_kg) - Decimal(slot.booked_kg)
        if quantity_kg > remaining:
            raise CapacityExceededError(
                f"Only {remaining} kg remaining in this slot",
                details={"remaining_kg": str(remaining), "requested_kg": str(quantity_kg)},
            )

    # 3. Prevent duplicate active booking: same farmer, same warehouse, same date
    dup_stmt = select(BookingSlot).where(
        BookingSlot.farmer_id == farmer.id,
        BookingSlot.warehouse_id == warehouse_id,
        BookingSlot.booking_date == booking_date,
        BookingSlot.status.in_([BookingStatus.PENDING, BookingStatus.CONFIRMED]),
    )
    if warehouse_slot_id is not None:
        dup_stmt = select(BookingSlot).where(
            BookingSlot.farmer_id == farmer.id,
            BookingSlot.warehouse_slot_id == warehouse_slot_id,
            BookingSlot.status.in_([BookingStatus.PENDING, BookingStatus.CONFIRMED]),
        )

    dup = await db.execute(dup_stmt)
    if dup.scalar_one_or_none() is not None:
        raise ConflictError("You already have an active booking for this warehouse on this date")

    normalized_vehicle = vehicle_number.strip().upper() if vehicle_number and vehicle_number.strip() else None

    # 4. Create booking linked to the physical warehouse (and optional manager slot if provided).
    booking = BookingSlot(
        farmer_id=farmer.id,
        grain_sale_id=grain_sale_id,
        warehouse_id=warehouse_id,
        warehouse_slot_id=warehouse_slot_id,
        booking_date=booking_date,
        delivery_address=delivery_address,
        vehicle_number=normalized_vehicle,
        grain_type=grain_type,
        quantity_kg=quantity_kg,
        status=BookingStatus.PENDING,
        notes=notes,
    )
    db.add(booking)

    # 5. Increment capacity atomically on warehouse (and slot if attached).
    if slot is not None:
        slot.booked_kg += quantity_kg
        slot.current_booking_count += 1
    warehouse.current_load_kg = Decimal(warehouse.current_load_kg or 0) + quantity_kg

    await db.flush()

    # 6. Notify (unit-consistent: always kg internally, quintal shown as a
    #    display conversion at the presentation layer, not recomputed here
    #    — this exact ambiguity is what caused the confirmed production bug
    #    in Master Plan §1.4).
    await notification_service.notify_user(
        db,
        user_id=farmer.id,
        title="Booking submitted",
        message=f"Your booking of {quantity_kg} kg ({kg_to_quintal(quantity_kg)} qtl) is pending confirmation.",
        type_=NotificationType.INFO,
        reference_type="booking_slot",
        reference_id=booking.id,
    )
    await notification_service.notify_roles(
        db,
        roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
        title="New warehouse booking",
        message=f"{farmer.name} booked {quantity_kg} kg at a warehouse slot.",
        reference_type="booking_slot",
        reference_id=booking.id,
    )

    # 7. Audit.
    await audit_service.record(
        db,
        actor_id=farmer.id,
        action="booking.create",
        entity_type="booking_slot",
        entity_id=booking.id,
        new_value={"quantity_kg": str(quantity_kg), "warehouse_slot_id": str(warehouse_slot_id)},
    )
    return booking


async def list_bookings_for_actor(
    db: AsyncSession,
    *,
    actor: User,
    params: PageParams,
    booking_date: date | None = None,
) -> tuple[list[BookingSlot], int]:
    filters = []
    if actor.role.value == "farmer":
        filters.append(BookingSlot.farmer_id == actor.id)
    if params.status and params.status.strip():
        filters.append(func.lower(cast(BookingSlot.status, String)) == params.status.strip().lower())
    if booking_date is not None:
        filters.append(BookingSlot.booking_date == booking_date)
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        warehouse_ids = select(Warehouse.id).where(Warehouse.name.ilike(like))
        filters.append(
            or_(
                BookingSlot.grain_type.ilike(like),
                BookingSlot.notes.ilike(like),
                BookingSlot.delivery_address.ilike(like),
                BookingSlot.farmer_id.in_(farmer_ids),
                BookingSlot.warehouse_id.in_(warehouse_ids),
            )
        )

    query = select(BookingSlot).where(*filters).options(selectinload(BookingSlot.warehouse_slot))
    count_query = select(func.count()).select_from(BookingSlot).where(*filters)
    if actor.role.value != "farmer":
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=BookingSlot.farmer_id
        )

    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {
            "booking_date": BookingSlot.booking_date,
            "grain_type": BookingSlot.grain_type,
            "quantity_kg": BookingSlot.quantity_kg,
            "status": BookingSlot.status,
            "created_at": BookingSlot.created_at,
        },
        params,
        BookingSlot.created_at,
        tie_breaker=BookingSlot.created_at,
    )
    query = (
        query.order_by(*order_by)
        .offset((params.page - 1) * params.page_size)
        .limit(params.page_size)
    )
    rows = (await db.execute(query)).scalars().all()
    return list(rows), total


async def update_booking_status(
    db: AsyncSession, *, actor: User, booking_id: uuid.UUID, new_status: BookingStatus, notes: str | None
) -> BookingSlot:
    # Lock the booking row (and its slot) for the duration of this
    # transition — required when the transition also needs to release
    # reserved capacity (cancellation) without racing a concurrent booking.
    result = await db.execute(select(BookingSlot).where(BookingSlot.id == booking_id).with_for_update())
    booking = result.scalar_one_or_none()
    if booking is None:
        raise NotFoundError("Booking not found")

    # A farmer reaches this endpoint only via the `booking.cancel.own`
    # permission (never `booking.review`) — restrict what they're
    # allowed to do here to cancelling their OWN booking. Everything
    # else (confirm, complete, cancel someone else's booking) requires
    # `booking.review`, i.e. manager/super_admin. This is the fix for
    # the "farmer can't cancel their own booking" gap noted in the
    # backend README's Known Simplifications.
    if actor.role == UserRole.FARMER:
        if booking.farmer_id != actor.id:
            raise ForbiddenError("You can only cancel your own bookings")
        if new_status != BookingStatus.CANCELLED:
            raise ForbiddenError("Farmers may only cancel a booking, not change it to any other status")
        if booking.status not in {BookingStatus.PENDING, BookingStatus.CONFIRMED}:
            raise InvalidStateTransitionError(
                f"Farmers cannot cancel a booking once it is {booking.status.value}",
                details={"from": booking.status.value, "to": BookingStatus.CANCELLED.value},
            )
    else:
        await region_scope.ensure_farmer_in_actor_region(db, actor=actor, farmer_id=booking.farmer_id)

    allowed_next = _VALID_TRANSITIONS.get(booking.status, set())
    if new_status not in allowed_next:
        raise InvalidStateTransitionError(
            f"Cannot move booking from {booking.status.value} to {new_status.value}",
            details={"from": booking.status.value, "to": new_status.value},
        )

    old_status = booking.status
    booking.status = new_status
    if notes:
        booking.notes = notes

    # Cancelling releases reserved capacity back to the slot and warehouse.
    if new_status == BookingStatus.CANCELLED:
      if booking.warehouse_slot_id:
        slot_result = await db.execute(
            select(WarehouseSlot).where(WarehouseSlot.id == booking.warehouse_slot_id).with_for_update()
        )
        slot = slot_result.scalar_one_or_none()
        if slot:
            slot.booked_kg = max(Decimal("0"), slot.booked_kg - booking.quantity_kg)
            slot.current_booking_count = max(0, slot.current_booking_count - 1)
      if booking.warehouse_id:
        wh_result = await db.execute(
            select(Warehouse).where(Warehouse.id == booking.warehouse_id).with_for_update()
        )
        wh = wh_result.scalar_one_or_none()
        if wh:
            wh.current_load_kg = max(Decimal("0"), Decimal(wh.current_load_kg or 0) - Decimal(booking.quantity_kg))

    await notification_service.notify_user(
        db,
        user_id=booking.farmer_id,
        title="Booking status updated",
        message=f"Your booking is now {new_status.value}.",
        type_=NotificationType.SUCCESS if new_status == BookingStatus.CONFIRMED else NotificationType.INFO,
        reference_type="booking_slot",
        reference_id=booking.id,
    )
    if actor.role == UserRole.FARMER:
        await notification_service.notify_roles(
            db,
            roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
            title="Booking cancelled by farmer",
            message=f"{actor.name} cancelled their {booking.grain_type} booking ({booking.quantity_kg} kg).",
            type_=NotificationType.WARNING,
            reference_type="booking_slot",
            reference_id=booking.id,
        )
    else:
        await notification_service.notify_super_admins(
            db,
            actor=actor,
            title="Booking status updated",
            message=f"{actor.name} updated booking ({booking.grain_type}, {booking.quantity_kg} kg) to {new_status.value}.",
            type_=NotificationType.SUCCESS if new_status == BookingStatus.CONFIRMED else NotificationType.INFO,
            reference_type="booking_slot",
            reference_id=booking.id,
        )
    await audit_service.record(
        db,
        actor_id=actor.id,
        action="booking.status_update",
        entity_type="booking_slot",
        entity_id=booking.id,
        old_value={"status": old_status.value},
        new_value={"status": new_status.value},
    )
    await db.flush()
    return booking


SLOT_LIST_MAX_ROWS = 500


async def list_slots_filtered(
    db: AsyncSession,
    *,
    warehouse_id: uuid.UUID | None = None,
    slot_date=None,
    include_inactive: bool = False,
) -> list[WarehouseSlot]:
    from datetime import date as _date

    query = select(WarehouseSlot)
    if warehouse_id is not None:
        query = query.where(WarehouseSlot.warehouse_id == warehouse_id)
    if slot_date is not None:
        query = query.where(WarehouseSlot.slot_date == slot_date)
    elif warehouse_id is None:
        # Unqualified listing would scan every slot ever created. Nobody
        # books into the past, so bound it to the forward-looking window
        # the caller can actually act on.
        query = query.where(WarehouseSlot.slot_date >= _date.today())
    if not include_inactive:
        query = query.where(WarehouseSlot.status.in_(BOOKABLE_SLOT_STATUSES))
    query = query.order_by(WarehouseSlot.slot_date.desc(), WarehouseSlot.start_time).limit(
        SLOT_LIST_MAX_ROWS
    )
    return list((await db.execute(query)).scalars().all())


async def get_warehouse(
    db: AsyncSession, *, warehouse_id: uuid.UUID, include_inactive: bool = False
) -> Warehouse:
    warehouse = await db.get(Warehouse, warehouse_id)
    if warehouse is None or (not include_inactive and not warehouse.is_active):
        raise NotFoundError("Warehouse not found")
    return warehouse


async def create_warehouse(
    db: AsyncSession, *, actor: User, name: str, address: str, total_capacity_kg: Decimal,
    location: str | None = None, contact_number: str | None = None, manager_id: uuid.UUID | None = None,
) -> Warehouse:
    warehouse = Warehouse(
        name=name.strip(),
        address=address.strip(),
        location=(location.strip() or None) if location is not None else None,
        contact_number=(contact_number.strip() or None) if contact_number is not None else None,
        total_capacity_kg=total_capacity_kg, manager_id=manager_id
    )
    db.add(warehouse)
    await db.flush()
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="New warehouse created",
        message=f"{actor.name} created warehouse '{warehouse.name}' ({total_capacity_kg} kg).",
        type_=NotificationType.INFO,
        reference_type="warehouse",
        reference_id=warehouse.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse.create", entity_type="warehouse", entity_id=warehouse.id,
        new_value={"name": name, "total_capacity_kg": str(total_capacity_kg)},
    )
    return warehouse


async def update_warehouse(
    db: AsyncSession, *, actor: User, warehouse_id: uuid.UUID, **fields
) -> Warehouse:
    result = await db.execute(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update()
    )
    warehouse = result.scalar_one_or_none()
    if warehouse is None:
        raise NotFoundError("Warehouse not found")

    new_total = fields.get("total_capacity_kg")
    if new_total is not None and new_total < warehouse.current_load_kg:
        raise CapacityExceededError(
            f"Cannot shrink total capacity below the current load of {warehouse.current_load_kg} kg",
            details={"current_load_kg": str(warehouse.current_load_kg), "requested_total_capacity_kg": str(new_total)},
        )

    old_val = {"name": warehouse.name, "total_capacity_kg": str(warehouse.total_capacity_kg)}
    for k, v in fields.items():
        if k in {"location", "contact_number"} and isinstance(v, str):
            v = v.strip() or None
        setattr(warehouse, k, v)

    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse updated",
        message=f"{actor.name} updated warehouse '{warehouse.name}' ({'active' if warehouse.is_active else 'inactive'}).",
        type_=NotificationType.INFO if warehouse.is_active else NotificationType.WARNING,
        reference_type="warehouse",
        reference_id=warehouse.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse.update", entity_type="warehouse", entity_id=warehouse.id,
        old_value=old_val,
        new_value={"name": warehouse.name, "total_capacity_kg": str(warehouse.total_capacity_kg)},
    )
    await db.flush()
    return warehouse


async def delete_warehouse(
    db: AsyncSession, *, actor: User, warehouse_id: uuid.UUID, reason: str | None = None
) -> None:
    from app.models.seed import Seed, SeedPurchase, SeedWarehouse

    result = await db.execute(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update()
    )
    warehouse = result.scalar_one_or_none()
    if warehouse is None:
        raise NotFoundError("Warehouse not found")

    # Safety checks: do NOT soft-delete if active bookings exist
    active_bookings_count = (
        await db.execute(
            select(func.count())
            .select_from(BookingSlot)
            .where(
                BookingSlot.warehouse_id == warehouse_id,
                BookingSlot.status.in_([
                    BookingStatus.PENDING,
                    BookingStatus.CONFIRMED,
                    BookingStatus.DELIVERED,
                    BookingStatus.INSPECTED,
                ]),
            )
        )
    ).scalar_one()
    if active_bookings_count > 0:
        raise ConflictError(
            f"Cannot delete warehouse: {active_bookings_count} active booking(s) exist",
            details={"active_bookings": active_bookings_count},
        )

    # Safety check: do NOT delete if inventory quantity > 0
    inv_total = (
        await db.execute(
            select(func.coalesce(func.sum(WarehouseInventory.quantity_kg), 0)).where(
                WarehouseInventory.warehouse_id == warehouse_id
            )
        )
    ).scalar_one()
    if inv_total > 0:
        raise ConflictError(
            f"Cannot delete warehouse: {inv_total} kg of grain inventory still stored",
            details={"stored_grain_kg": str(inv_total)},
        )

    historical_bookings_count = (
        await db.execute(
            select(func.count())
            .select_from(BookingSlot)
            .where(BookingSlot.warehouse_id == warehouse_id)
        )
    ).scalar_one()

    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse deleted",
        message=f"{actor.name} removed warehouse '{warehouse.name}'.",
        type_=NotificationType.WARNING,
        reference_type="warehouse",
        reference_id=warehouse.id,
    )
    await audit_service.record(
        db,
        actor_id=actor.id,
        action="warehouse.delete",
        entity_type="warehouse",
        entity_id=warehouse.id,
        new_value={"reason": reason} if reason else None,
    )

    if historical_bookings_count > 0:
        if not warehouse.is_active:
            raise ConflictError(
                "Cannot permanently delete warehouse: historical booking records reference this facility. It remains inactive.",
                details={"historical_bookings": historical_bookings_count},
            )
        warehouse.is_active = False
        await db.flush()
        return

    await db.execute(
        Seed.__table__.update().where(Seed.warehouse_id == warehouse_id).values(warehouse_id=None)
    )
    await db.execute(
        SeedPurchase.__table__.update()
        .where(SeedPurchase.warehouse_id == warehouse_id)
        .values(warehouse_id=None)
    )
    await db.execute(
        SeedWarehouse.__table__.delete().where(SeedWarehouse.warehouse_id == warehouse_id)
    )
    await db.execute(
        WarehouseInventory.__table__.delete().where(WarehouseInventory.warehouse_id == warehouse_id)
    )
    await db.execute(
        WarehouseSlot.__table__.delete().where(WarehouseSlot.warehouse_id == warehouse_id)
    )
    await db.delete(warehouse)
    await db.flush()


async def get_warehouse_inventory(db: AsyncSession, *, warehouse_id: uuid.UUID) -> list[WarehouseInventory]:
    warehouse = await db.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise NotFoundError("Warehouse not found")
    result = await db.execute(
        select(WarehouseInventory).where(WarehouseInventory.warehouse_id == warehouse_id)
    )
    return list(result.scalars().all())


async def delete_slot(db: AsyncSession, *, actor: User, slot_id: uuid.UUID) -> None:
    result = await db.execute(
        select(WarehouseSlot).where(WarehouseSlot.id == slot_id).with_for_update()
    )
    slot = result.scalar_one_or_none()
    if slot is None:
        raise NotFoundError("Warehouse slot not found")

    if slot.booked_kg > 0 or slot.current_booking_count > 0:
        raise ConflictError(
            "Cannot delete warehouse slot: active bookings exist for this slot",
            details={"booked_kg": str(slot.booked_kg), "current_booking_count": slot.current_booking_count},
        )

    slot.status = "cancelled"
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse slot cancelled",
        message=f"{actor.name} cancelled warehouse slot for {slot.slot_date}.",
        type_=NotificationType.WARNING,
        reference_type="warehouse_slot",
        reference_id=slot.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse_slot.delete", entity_type="warehouse_slot", entity_id=slot.id
    )
    await db.flush()


async def add_inventory(
    db: AsyncSession, *, actor: User, warehouse_id: uuid.UUID, grain_type: str, quantity_kg: Decimal
) -> WarehouseInventory:
    if quantity_kg <= Decimal("0"):
        raise ValidationError("quantity_kg must be greater than zero")
    result = await db.execute(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update()
    )
    warehouse = result.scalar_one_or_none()
    if warehouse is None:
        raise NotFoundError("Warehouse not found")

    if warehouse.current_load_kg + quantity_kg > warehouse.total_capacity_kg:
        raise CapacityExceededError(
            "Adding this quantity would exceed the warehouse's total capacity",
            details={
                "capacity_kg": str(warehouse.total_capacity_kg),
                "current_load_kg": str(warehouse.current_load_kg),
                "requested_kg": str(quantity_kg),
            },
        )

    row_result = await db.execute(
        select(WarehouseInventory)
        .where(
            WarehouseInventory.warehouse_id == warehouse_id,
            WarehouseInventory.grain_type == grain_type,
        )
        .with_for_update()
    )
    row = row_result.scalar_one_or_none()
    if row is None:
        row = WarehouseInventory(warehouse_id=warehouse_id, grain_type=grain_type, quantity_kg=quantity_kg)
        db.add(row)
    else:
        row.quantity_kg += quantity_kg

    warehouse.current_load_kg += quantity_kg
    await db.flush()
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse inventory added",
        message=f"{actor.name} added {quantity_kg} kg of {grain_type} to '{warehouse.name}'.",
        type_=NotificationType.INFO,
        reference_type="warehouse",
        reference_id=warehouse_id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse.inventory_add", entity_type="warehouse",
        entity_id=warehouse_id, new_value={"grain_type": grain_type, "quantity_kg": str(quantity_kg)},
    )
    return row


async def create_slot(
    db: AsyncSession, *, actor: User, warehouse_id: uuid.UUID, slot_date, start_time, end_time,
    capacity_kg: Decimal,
) -> WarehouseSlot:
    warehouse = await db.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise NotFoundError("Warehouse not found")
    if end_time <= start_time:
        raise ConflictError("Slot end time must be after its start time")

    slot = WarehouseSlot(
        warehouse_id=warehouse_id, slot_date=slot_date, start_time=start_time,
        end_time=end_time, capacity_kg=capacity_kg,
    )
    db.add(slot)
    await db.flush()
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse slot created",
        message=f"{actor.name} created a {capacity_kg} kg slot at '{warehouse.name}' for {slot_date}.",
        type_=NotificationType.INFO,
        reference_type="warehouse_slot",
        reference_id=slot.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse_slot.create", entity_type="warehouse_slot",
        entity_id=slot.id, new_value={"slot_date": str(slot_date), "capacity_kg": str(capacity_kg)},
    )
    return slot


async def update_slot(
    db: AsyncSession, *, actor: User, slot_id: uuid.UUID, status: str | None, capacity_kg: Decimal | None
) -> WarehouseSlot:
    result = await db.execute(select(WarehouseSlot).where(WarehouseSlot.id == slot_id).with_for_update())
    slot = result.scalar_one_or_none()
    if slot is None:
        raise NotFoundError("Warehouse slot not found")

    old = {"status": slot.status, "capacity_kg": str(slot.capacity_kg)}
    if status is not None:
        if status not in ("active", "cancelled"):
            raise ConflictError("Slot status must be 'active' or 'cancelled'")
        slot.status = status
    if capacity_kg is not None:
        if capacity_kg < slot.booked_kg:
            raise CapacityExceededError(
                f"Cannot shrink capacity below the {slot.booked_kg} kg already booked",
                details={"booked_kg": str(slot.booked_kg), "requested_capacity_kg": str(capacity_kg)},
            )
        slot.capacity_kg = capacity_kg

    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Warehouse slot updated",
        message=f"{actor.name} updated warehouse slot ({slot.slot_date}) to {slot.status} ({slot.capacity_kg} kg).",
        type_=NotificationType.INFO,
        reference_type="warehouse_slot",
        reference_id=slot.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="warehouse_slot.update", entity_type="warehouse_slot",
        entity_id=slot.id, old_value=old,
        new_value={"status": slot.status, "capacity_kg": str(slot.capacity_kg)},
    )
    await db.flush()
    return slot
