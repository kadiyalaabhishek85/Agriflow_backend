"""
Grain Sales & Procurement Inspection service (Master Plan Module 8).

Ports the verified sequence from `procure_grain_booking` / `inspect_crop`
/ `review_grain_sale` / `pay_grain_sale`: lock booking -> validate
quantity -> record quality inspection -> calculate amount from
market_rates -> update grain_sales -> ledger -> notify -> audit.

The amount is pinned at review time onto the grain_sales row
(price_per_kg / total_amount) so a later market_rates change never
retroactively alters an already-reviewed sale (Master Plan Module 8).

State machine (Master Plan §23): pending -> approved -> paid, or
pending -> rejected. No other transition is permitted.
"""
import uuid
from decimal import Decimal

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import InvalidStateTransitionError, NotFoundError, ValidationError
from app.models.enums import (
    GrainSaleStatus,
    NotificationType,
    TransactionDirection,
    TransactionReferenceType,
    TransactionStatus,
    UserRole,
)
from app.models.grain import CropInspection, GrainSale
from app.models.ledger import Transaction
from app.models.user import User
from app.models.warehouse import BookingSlot
from app.schemas.common import PageParams
from app.services import audit_service, market_rate_service, notification_service, region_scope

_VALID_TRANSITIONS: dict[GrainSaleStatus, set[GrainSaleStatus]] = {
    GrainSaleStatus.PENDING: {
        GrainSaleStatus.RECEIVED,
        GrainSaleStatus.APPROVED,
        GrainSaleStatus.REJECTED,
        GrainSaleStatus.CANCELLED,
    },
    GrainSaleStatus.RECEIVED: {GrainSaleStatus.APPROVED, GrainSaleStatus.REJECTED},
    GrainSaleStatus.APPROVED: {GrainSaleStatus.PAID},
    GrainSaleStatus.REJECTED: set(),
    GrainSaleStatus.PAID: set(),
    GrainSaleStatus.CANCELLED: set(),
}


async def get_own_grain_sale(db: AsyncSession, *, farmer: User, sale_id: uuid.UUID) -> GrainSale:
    sale = await db.get(GrainSale, sale_id)
    if sale is None or sale.farmer_id != farmer.id:
        raise NotFoundError("Grain sale not found")
    return sale


async def cancel_own_grain_sale(db: AsyncSession, *, farmer: User, sale_id: uuid.UUID) -> GrainSale:
    result = await db.execute(select(GrainSale).where(GrainSale.id == sale_id).with_for_update())
    sale = result.scalar_one_or_none()
    if sale is None or sale.farmer_id != farmer.id:
        raise NotFoundError("Grain sale not found")
    if GrainSaleStatus.CANCELLED not in _VALID_TRANSITIONS.get(sale.status, set()):
        raise InvalidStateTransitionError(
            f"Cannot cancel a grain sale offer in status {sale.status.value}",
            details={"from": sale.status.value, "to": GrainSaleStatus.CANCELLED.value},
        )
    sale.status = GrainSaleStatus.CANCELLED
    await notification_service.notify_permission(
        db,
        permission="grain_sale.review",
        farmer_id=farmer.id,
        title="Grain sale offer cancelled",
        message=f"{farmer.name} cancelled their {sale.grain_type} offer ({sale.raw_material_kg} kg).",
        type_=NotificationType.WARNING,
        reference_type="grain_sale",
        reference_id=sale.id,
        exclude_user_ids=[farmer.id],
    )
    await audit_service.record(
        db,
        actor_id=farmer.id,
        action="grain_sale.cancel",
        entity_type="grain_sale",
        entity_id=sale.id,
        old_value={"status": GrainSaleStatus.PENDING.value},
        new_value={"status": GrainSaleStatus.CANCELLED.value},
    )
    await db.flush()
    return sale


async def create_grain_sale(
    db: AsyncSession,
    *,
    farmer: User,
    grain_type: str,
    grade,
    raw_material_kg: Decimal,
    crop_id: uuid.UUID | None,
    offered_price_per_kg: Decimal | None = None,
    notes: str | None = None,
) -> GrainSale:
    if crop_id is not None:
        from app.models.crop import Crop

        owned = await db.execute(
            select(Crop.id).where(Crop.id == crop_id, Crop.farmer_id == farmer.id, Crop.deleted_at.is_(None))
        )
        if owned.scalar_one_or_none() is None:
            raise NotFoundError("Crop not found")

    sale = GrainSale(
        farmer_id=farmer.id,
        crop_id=crop_id,
        grain_type=grain_type,
        grade=grade,
        raw_material_kg=raw_material_kg,
        offered_price_per_kg=offered_price_per_kg,
        notes=notes,
        status=GrainSaleStatus.PENDING,
    )
    db.add(sale)
    await db.flush()
    await notification_service.notify_permission(
        db,
        permission="grain_sale.review",
        farmer_id=farmer.id,
        title="New grain sale request",
        message=f"{farmer.name} submitted {raw_material_kg} kg of {grain_type} (Grade {grade.value}).",
        type_=NotificationType.INFO,
        reference_type="grain_sale",
        reference_id=sale.id,
        exclude_user_ids=[farmer.id],
    )
    await audit_service.record(db, actor_id=farmer.id, action="grain_sale.create", entity_type="grain_sale", entity_id=sale.id)
    return sale


async def list_grain_sales_for_actor(db: AsyncSession, *, actor: User, params: PageParams) -> tuple[list[GrainSale], int]:
    filters = []
    if actor.role.value == "farmer":
        filters.append(GrainSale.farmer_id == actor.id)
    if params.status and params.status.strip():
        filters.append(func.lower(cast(GrainSale.status, String)) == params.status.strip().lower())
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        filters.append(
            or_(
                GrainSale.grain_type.ilike(like),
                GrainSale.notes.ilike(like),
                GrainSale.farmer_id.in_(farmer_ids),
            )
        )

    query = select(GrainSale).where(*filters)
    count_query = select(func.count()).select_from(GrainSale).where(*filters)
    if actor.role.value != "farmer":
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=GrainSale.farmer_id
        )

    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {
            "grain_type": GrainSale.grain_type,
            "good_material_kg": GrainSale.good_material_kg,
            "total_amount": GrainSale.total_amount,
            "status": GrainSale.status,
            "created_at": GrainSale.created_at,
        },
        params,
        GrainSale.created_at,
        tie_breaker=GrainSale.created_at,
    )
    query = query.order_by(*order_by).offset((params.page - 1) * params.page_size).limit(params.page_size)
    rows = (await db.execute(query)).scalars().all()
    return list(rows), total


async def review_grain_sale(
    db: AsyncSession,
    *,
    manager: User,
    sale_id: uuid.UUID,
    booking_slot_id: uuid.UUID | None,
    good_quantity_kg: Decimal,
    bad_quantity_kg: Decimal,
    rejection_reason: str | None,
    approve: bool,
    price_per_kg: Decimal | None = None,
    total_amount: Decimal | None = None,
) -> GrainSale:
    from app.core.exceptions import ConflictError
    from app.models.enums import BookingStatus
    from app.models.warehouse import Warehouse, WarehouseInventory

    # Lock the grain sale row for the duration of the review.
    result = await db.execute(select(GrainSale).where(GrainSale.id == sale_id).with_for_update())
    sale = result.scalar_one_or_none()
    if sale is None:
        raise NotFoundError("Grain sale not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=manager, farmer_id=sale.farmer_id)

    old_status = sale.status
    prior_good_kg = Decimal(sale.good_material_kg or 0)
    target_status = GrainSaleStatus.APPROVED if approve else GrainSaleStatus.REJECTED
    allowed = _VALID_TRANSITIONS.get(sale.status, set())
    if target_status not in allowed:
        raise InvalidStateTransitionError(
            f"Cannot move grain sale from {sale.status.value} to {target_status.value}",
            details={"from": sale.status.value, "to": target_status.value},
        )

    if good_quantity_kg < 0 or bad_quantity_kg < 0:
        raise ValidationError("Inspection quantities must be zero or greater")
    if abs((good_quantity_kg + bad_quantity_kg) - sale.raw_material_kg) > Decimal("0.01"):
        raise ValidationError(
            "good_quantity_kg + bad_quantity_kg must equal raw_material_kg",
            details={
                "raw_material_kg": str(sale.raw_material_kg),
                "good_quantity_kg": str(good_quantity_kg),
                "bad_quantity_kg": str(bad_quantity_kg),
            },
        )

    booking: BookingSlot | None = None
    if booking_slot_id is not None:
        booking = (
            await db.execute(select(BookingSlot).where(BookingSlot.id == booking_slot_id).with_for_update())
        ).scalar_one_or_none()
        if booking is None:
            raise NotFoundError("Booking slot not found")
    else:
        booking = (
            await db.execute(
                select(BookingSlot).where(BookingSlot.grain_sale_id == sale.id).with_for_update().limit(1)
            )
        ).scalar_one_or_none()

    resolved_booking_id: uuid.UUID | None = booking.id if booking is not None else None
    if booking is not None:
        if booking.farmer_id != sale.farmer_id:
            raise ValidationError("Booking does not belong to this farmer")
        if booking.grain_sale_id is not None and booking.grain_sale_id != sale.id:
            raise ConflictError("Booking is already linked to a different grain sale")
        if booking.status == BookingStatus.CANCELLED:
            raise InvalidStateTransitionError(
                "Cannot review a grain sale against a cancelled booking",
                details={"booking_status": booking.status.value},
            )
        if booking.grain_sale_id is None:
            booking.grain_sale_id = sale.id

    # Record or update the quality inspection when linked to a delivery booking slot
    # (`crop_inspections.booking_slot_id` is NOT NULL in the database schema).
    if resolved_booking_id is not None:
        existing_insp = (
            await db.execute(
                select(CropInspection).where(CropInspection.booking_slot_id == resolved_booking_id)
            )
        ).scalar_one_or_none()
        if existing_insp is not None:
            if old_status == GrainSaleStatus.PENDING and existing_insp.grain_sale_id != sale.id:
                raise ConflictError("This booking has already been inspected")
            existing_insp.good_quantity_kg = good_quantity_kg
            existing_insp.bad_quantity_kg = bad_quantity_kg
            existing_insp.rejection_reason = rejection_reason
        else:
            db.add(
                CropInspection(
                    booking_slot_id=resolved_booking_id,
                    grain_sale_id=sale.id,
                    inspector_id=manager.id,
                    good_quantity_kg=good_quantity_kg,
                    bad_quantity_kg=bad_quantity_kg,
                    rejection_reason=rejection_reason,
                )
            )

    sale.wastage_kg = bad_quantity_kg
    sale.good_material_kg = good_quantity_kg
    sale.status = target_status

    if approve:
        # Resolve the market rate unless the admin explicitly supplied an
        # adjusted rate or total payout during review.
        if price_per_kg is not None:
            resolved_rate = price_per_kg
        elif total_amount is not None and good_quantity_kg > 0:
            resolved_rate = (total_amount / good_quantity_kg).quantize(Decimal("0.01"))
        else:
            resolved_rate = await market_rate_service.resolve_price_per_kg(
                db, crop_type=sale.grain_type, grade=sale.grade
            )
        resolved_total = (
            total_amount.quantize(Decimal("0.01"))
            if total_amount is not None
            else (resolved_rate * good_quantity_kg).quantize(Decimal("0.01"))
        )
        if resolved_rate <= 0 and resolved_total <= 0:
            raise ValidationError(
                f"No active market rate configured for {sale.grain_type} (Grade {sale.grade.value})"
            )
        sale.price_per_kg = resolved_rate
        sale.total_amount = resolved_total
    elif old_status == GrainSaleStatus.RECEIVED and booking is not None and prior_good_kg > 0:
        # Roll back warehouse inventory & load that inspect_booking credited.
        inv = (
            await db.execute(
                select(WarehouseInventory)
                .where(
                    WarehouseInventory.warehouse_id == booking.warehouse_id,
                    WarehouseInventory.grain_type == sale.grain_type,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if inv is not None:
            inv.quantity_kg = max(Decimal("0"), Decimal(inv.quantity_kg or 0) - prior_good_kg)
        wh = (
            await db.execute(select(Warehouse).where(Warehouse.id == booking.warehouse_id).with_for_update())
        ).scalar_one_or_none()
        if wh is not None:
            wh.current_load_kg = max(Decimal("0"), Decimal(wh.current_load_kg or 0) - prior_good_kg)

    await audit_service.record(
        db,
        actor_id=manager.id,
        action="grain_sale.review",
        entity_type="grain_sale",
        entity_id=sale.id,
        new_value={"status": sale.status.value, "good_material_kg": str(good_quantity_kg)},
    )
    await notification_service.notify_user(
        db,
        user_id=sale.farmer_id,
        title="Grain sale reviewed",
        message=f"Your grain sale was {sale.status.value}."
        + (f" Amount: ₹{sale.total_amount}" if approve else ""),
        type_=NotificationType.SUCCESS if approve else NotificationType.WARNING,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=manager,
        title="Grain sale reviewed",
        message=f"{manager.name} marked grain sale ({sale.grain_type}) as {sale.status.value}.",
        type_=NotificationType.SUCCESS if approve else NotificationType.WARNING,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await db.flush()
    return sale


async def pay_grain_sale(db: AsyncSession, *, manager: User, sale_id: uuid.UUID, payment_reference: str | None) -> GrainSale:
    result = await db.execute(select(GrainSale).where(GrainSale.id == sale_id).with_for_update())
    sale = result.scalar_one_or_none()
    if sale is None:
        raise NotFoundError("Grain sale not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=manager, farmer_id=sale.farmer_id)

    allowed = _VALID_TRANSITIONS.get(sale.status, set())
    if GrainSaleStatus.PAID not in allowed:
        raise InvalidStateTransitionError(
            f"Cannot pay a grain sale in status {sale.status.value}",
            details={"from": sale.status.value, "to": GrainSaleStatus.PAID.value},
        )
    if Decimal(sale.total_amount or 0) <= 0:
        raise ValidationError("Cannot pay a grain sale with zero or negative total_amount")

    existing_txn = (
        await db.execute(
            select(Transaction.id).where(
                Transaction.reference_type == TransactionReferenceType.GRAIN_SALE,
                Transaction.reference_id == sale.id,
                Transaction.status == TransactionStatus.COMPLETED,
            )
        )
    ).scalar_one_or_none()
    if existing_txn is not None:
        from app.core.exceptions import ConflictError

        raise ConflictError("Payment for this grain sale has already been recorded")

    sale.status = GrainSaleStatus.PAID

    db.add(
        Transaction(
            reference_type=TransactionReferenceType.GRAIN_SALE,
            reference_id=sale.id,
            farmer_id=sale.farmer_id,
            amount=sale.total_amount,
            direction=TransactionDirection.CREDIT,
            status=TransactionStatus.COMPLETED,
            description=f"Grain sale payment: {sale.grain_type} ({sale.good_material_kg} kg)",
            transaction_id=payment_reference,
        )
    )

    await notification_service.notify_user(
        db,
        user_id=sale.farmer_id,
        title="Payment released",
        message=f"₹{sale.total_amount} has been credited for your grain sale.",
        type_=NotificationType.SUCCESS,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=manager,
        title="Grain sale payment released",
        message=f"{manager.name} released ₹{sale.total_amount} for {sale.grain_type}.",
        type_=NotificationType.SUCCESS,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await audit_service.record(
        db, actor_id=manager.id, action="grain_sale.pay", entity_type="grain_sale", entity_id=sale.id,
        new_value={"amount": str(sale.total_amount)},
    )
    await db.flush()
    return sale


async def procure_grain(
    db: AsyncSession,
    *,
    manager: User,
    farmer_id: uuid.UUID,
    grain_type: str,
    grade,
    raw_material_kg: Decimal,
    good_material_kg: Decimal,
    wastage_kg: Decimal,
    warehouse_id: uuid.UUID | None = None,
) -> GrainSale:
    from app.core.exceptions import ValidationError
    from app.models.user import User as UserModel
    from app.services import booking_service

    farmer = await db.get(UserModel, farmer_id)
    if farmer is None or farmer.role != UserRole.FARMER:
        raise NotFoundError("Farmer not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=manager, farmer_id=farmer_id)
    if abs((good_material_kg + wastage_kg) - raw_material_kg) > Decimal("0.01"):
        raise ValidationError(
            "good_material_kg + wastage_kg must equal raw_material_kg",
            details={
                "raw_material_kg": str(raw_material_kg),
                "good_material_kg": str(good_material_kg),
                "wastage_kg": str(wastage_kg),
            },
        )

    price_per_kg = await market_rate_service.resolve_price_per_kg(db, crop_type=grain_type, grade=grade)
    sale = GrainSale(
        farmer_id=farmer_id,
        grain_type=grain_type,
        grade=grade,
        raw_material_kg=raw_material_kg,
        good_material_kg=good_material_kg,
        wastage_kg=wastage_kg,
        price_per_kg=price_per_kg,
        total_amount=(price_per_kg * good_material_kg).quantize(Decimal("0.01")),
        status=GrainSaleStatus.RECEIVED,
    )
    db.add(sale)
    await db.flush()

    if warehouse_id is not None and good_material_kg > 0:
        await booking_service.add_inventory(
            db,
            actor=manager,
            warehouse_id=warehouse_id,
            grain_type=grain_type,
            quantity_kg=good_material_kg,
        )

    await notification_service.notify_roles(
        db,
        roles=[UserRole.SUPER_ADMIN],
        title="Crop procured",
        message=f"{good_material_kg} kg of {grain_type} procured from {farmer.name} - ready for payment.",
        type_=NotificationType.INFO,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await audit_service.record(
        db, actor_id=manager.id, action="grain_sale.procure", entity_type="grain_sale", entity_id=sale.id,
        new_value={"good_material_kg": str(good_material_kg), "total_amount": str(sale.total_amount)},
    )
    await db.flush()
    return sale


async def inspect_booking(
    db: AsyncSession,
    *,
    inspector: User,
    booking_id: uuid.UUID,
    good_quantity_kg: Decimal,
    bad_quantity_kg: Decimal,
    rejection_reason: str | None,
    notes: str | None,
) -> CropInspection:
    from app.core.exceptions import ConflictError, ValidationError
    from app.models.enums import BookingStatus

    result = await db.execute(select(BookingSlot).where(BookingSlot.id == booking_id).with_for_update())
    booking = result.scalar_one_or_none()
    if booking is None:
        raise NotFoundError("Booking not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=inspector, farmer_id=booking.farmer_id)
    if booking.status != BookingStatus.DELIVERED:
        raise InvalidStateTransitionError(
            f"Inspection requires a delivered booking, but this one is {booking.status.value}",
            details={"from": booking.status.value, "expected": BookingStatus.DELIVERED.value},
        )
    if abs((good_quantity_kg + bad_quantity_kg) - booking.quantity_kg) > Decimal("0.01"):
        raise ValidationError(
            "good_quantity_kg + bad_quantity_kg must equal the booked quantity",
            details={
                "booked_kg": str(booking.quantity_kg),
                "good_quantity_kg": str(good_quantity_kg),
                "bad_quantity_kg": str(bad_quantity_kg),
            },
        )

    existing = await db.execute(select(CropInspection).where(CropInspection.booking_slot_id == booking_id))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("This booking has already been inspected")
    if booking.grain_sale_id is None:
        raise ConflictError("No grain sale is linked to this booking")

    sale_result = await db.execute(
        select(GrainSale).where(GrainSale.id == booking.grain_sale_id).with_for_update()
    )
    sale = sale_result.scalar_one_or_none()
    if sale is None:
        raise NotFoundError("Linked grain sale not found")
    if GrainSaleStatus.RECEIVED not in _VALID_TRANSITIONS.get(sale.status, set()):
        raise InvalidStateTransitionError(
            f"Cannot record an inspection against a grain sale in status {sale.status.value}",
            details={"from": sale.status.value, "to": GrainSaleStatus.RECEIVED.value},
        )

    inspection = CropInspection(
        booking_slot_id=booking_id,
        grain_sale_id=sale.id,
        inspector_id=inspector.id,
        good_quantity_kg=good_quantity_kg,
        bad_quantity_kg=bad_quantity_kg,
        rejection_reason=rejection_reason,
        notes=notes,
    )
    db.add(inspection)

    price_per_kg = await market_rate_service.resolve_price_per_kg(
        db, crop_type=sale.grain_type, grade=sale.grade
    )
    sale.raw_material_kg = booking.quantity_kg
    sale.good_material_kg = good_quantity_kg
    sale.wastage_kg = bad_quantity_kg
    sale.price_per_kg = price_per_kg
    sale.total_amount = (price_per_kg * good_quantity_kg).quantize(Decimal("0.01"))
    sale.status = GrainSaleStatus.RECEIVED
    booking.status = BookingStatus.INSPECTED

    # Sync warehouse inventory: release rejected bad_quantity_kg from reserved load
    # and credit accepted good_quantity_kg into warehouse_inventory.
    from app.models.warehouse import Warehouse, WarehouseInventory

    wh = (
        await db.execute(select(Warehouse).where(Warehouse.id == booking.warehouse_id).with_for_update())
    ).scalar_one_or_none()
    if wh is not None and bad_quantity_kg > 0:
        wh.current_load_kg = max(Decimal("0"), Decimal(wh.current_load_kg or 0) - bad_quantity_kg)

    if good_quantity_kg > 0:
        inv = (
            await db.execute(
                select(WarehouseInventory)
                .where(
                    WarehouseInventory.warehouse_id == booking.warehouse_id,
                    WarehouseInventory.grain_type == sale.grain_type,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if inv is None:
            db.add(
                WarehouseInventory(
                    warehouse_id=booking.warehouse_id,
                    grain_type=sale.grain_type,
                    quantity_kg=good_quantity_kg,
                )
            )
        else:
            inv.quantity_kg = Decimal(inv.quantity_kg or 0) + good_quantity_kg

    await notification_service.notify_user(
        db,
        user_id=sale.farmer_id,
        title="Delivery inspected",
        message=f"Inspection complete: {good_quantity_kg} kg accepted, {bad_quantity_kg} kg rejected.",
        type_=NotificationType.INFO,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await notification_service.notify_roles(
        db,
        roles=[UserRole.SUPER_ADMIN],
        title="Grain delivery inspected",
        message=f"{sale.grain_type} inspection complete: {good_quantity_kg} kg accepted.",
        type_=NotificationType.INFO,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await audit_service.record(
        db, actor_id=inspector.id, action="grain_sale.inspect", entity_type="grain_sale", entity_id=sale.id,
        new_value={"good_quantity_kg": str(good_quantity_kg), "bad_quantity_kg": str(bad_quantity_kg)},
    )
    await db.flush()
    return inspection


async def update_yield(
    db: AsyncSession,
    *,
    manager: User,
    sale_id: uuid.UUID,
    good_material_kg: Decimal,
    wastage_kg: Decimal,
    price_per_kg: Decimal | None = None,
    total_amount: Decimal | None = None,
) -> GrainSale:
    from app.core.exceptions import ConflictError

    result = await db.execute(select(GrainSale).where(GrainSale.id == sale_id).with_for_update())
    sale = result.scalar_one_or_none()
    if sale is None:
        raise NotFoundError("Grain sale not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=manager, farmer_id=sale.farmer_id)
    if sale.status in (GrainSaleStatus.PAID, GrainSaleStatus.REJECTED):
        raise ConflictError(f"Cannot adjust the yield of a {sale.status.value} grain sale")

    old = {
        "good_material_kg": str(sale.good_material_kg),
        "wastage_kg": str(sale.wastage_kg),
        "price_per_kg": str(sale.price_per_kg) if sale.price_per_kg is not None else None,
        "total_amount": str(sale.total_amount),
    }
    if price_per_kg is not None:
        resolved_price = price_per_kg
    elif total_amount is not None and good_material_kg > 0:
        resolved_price = (total_amount / good_material_kg).quantize(Decimal("0.01"))
    else:
        resolved_price = await market_rate_service.resolve_price_per_kg(
            db, crop_type=sale.grain_type, grade=sale.grade
        )

    resolved_total = (
        total_amount.quantize(Decimal("0.01"))
        if total_amount is not None
        else (resolved_price * good_material_kg).quantize(Decimal("0.01"))
    )

    sale.good_material_kg = good_material_kg
    sale.wastage_kg = wastage_kg
    sale.raw_material_kg = good_material_kg + wastage_kg
    sale.price_per_kg = resolved_price
    sale.total_amount = resolved_total
    if sale.status == GrainSaleStatus.PENDING:
        sale.status = GrainSaleStatus.RECEIVED

    await notification_service.notify_roles(
        db,
        roles=[UserRole.SUPER_ADMIN],
        title="Procurement yield updated",
        message=f"Yield for {sale.grain_type} updated to {good_material_kg} kg good / {wastage_kg} kg waste.",
        type_=NotificationType.INFO,
        reference_type="grain_sale",
        reference_id=sale.id,
    )
    await audit_service.record(
        db, actor_id=manager.id, action="grain_sale.yield_update", entity_type="grain_sale",
        entity_id=sale.id, old_value=old,
        new_value={
            "good_material_kg": str(good_material_kg),
            "wastage_kg": str(wastage_kg),
            "price_per_kg": str(resolved_price),
            "total_amount": str(resolved_total),
        },
    )
    await db.flush()
    return sale
