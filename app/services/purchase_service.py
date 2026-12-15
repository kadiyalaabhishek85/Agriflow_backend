"""
Seed & Seed Purchase service (Master Plan Module 6 — concurrency-critical).

`purchase_seeds` ports the verified sequence from the legacy PostgreSQL
RPC of the same name (Master Plan §8): lock seed row -> validate stock ->
decrement -> insert purchase -> insert ledger transaction -> notify ->
audit, all in one DB transaction. The `SELECT ... FOR UPDATE` here is
the same pessimistic-locking behavior confirmed present in the shipped
migrations and MUST be preserved — removing it re-introduces the exact
oversell race the legacy schema was built to prevent (Master Plan §1.3 /
§9 / §39).
"""
import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import String, bindparam, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, InsufficientStockError, NotFoundError, ValidationError
from app.models.enums import (
    NotificationType,
    PaymentStatus,
    TransactionDirection,
    TransactionReferenceType,
    TransactionStatus,
    UserRole,
)
from app.models.ledger import IdempotencyRecord, Transaction
from app.models.seed import Seed, SeedPurchase, SeedWarehouse
from app.models.user import User
from app.models.warehouse import Warehouse
from app.schemas.common import PageParams
from app.services import audit_service, notification_service, region_scope, sms_service


def _generate_invoice_number(prefix: str) -> str:
    return f"{prefix}-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"


async def list_seeds(db: AsyncSession, *, active_only: bool = True) -> list[Seed]:
    query = select(Seed)
    if active_only:
        query = query.where(Seed.is_active.is_(True))
    result = await db.execute(query.order_by(Seed.name))
    return list(result.scalars().all())


async def get_warehouses_for_seeds(
    db: AsyncSession, seed_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[Warehouse]]:
    if not seed_ids:
        return {}
    stmt = (
        select(SeedWarehouse.seed_id, Warehouse)
        .join(Warehouse, Warehouse.id == SeedWarehouse.warehouse_id)
        .where(SeedWarehouse.seed_id.in_(seed_ids), Warehouse.is_active.is_(True))
        .order_by(Warehouse.name)
    )
    res = await db.execute(stmt)
    mapping: dict[uuid.UUID, list[Warehouse]] = {sid: [] for sid in seed_ids}
    for sid, wh in res.all():
        mapping[sid].append(wh)
    return mapping


async def list_seed_warehouses(db: AsyncSession, seed_id: uuid.UUID) -> list[Warehouse]:
    seed = await db.get(Seed, seed_id)
    if seed is None:
        raise NotFoundError("Seed not found")
    stmt = (
        select(Warehouse)
        .join(SeedWarehouse, SeedWarehouse.warehouse_id == Warehouse.id)
        .where(SeedWarehouse.seed_id == seed_id, Warehouse.is_active.is_(True))
        .order_by(Warehouse.name)
    )
    return list((await db.execute(stmt)).scalars().all())


async def assign_seed_warehouses(
    db: AsyncSession, *, admin: User, seed_id: uuid.UUID, warehouse_ids: list[uuid.UUID]
) -> list[Warehouse]:
    seed = await db.get(Seed, seed_id)
    if seed is None:
        raise NotFoundError("Seed not found")
    unique_ids = list(dict.fromkeys(warehouse_ids))
    existing_links = (
        await db.execute(select(SeedWarehouse.warehouse_id).where(SeedWarehouse.seed_id == seed_id))
    ).scalars().all()
    existing_set = set(existing_links)

    for wid in unique_ids:
        wh = await db.get(Warehouse, wid)
        if wh is None or not wh.is_active:
            raise ValidationError(f"Warehouse '{wid}' does not exist or is inactive")
        if wid not in existing_set:
            db.add(SeedWarehouse(seed_id=seed_id, warehouse_id=wid))
            existing_set.add(wid)

    if not seed.warehouse_id and unique_ids:
        seed.warehouse_id = unique_ids[0]

    await audit_service.record(
        db,
        actor_id=admin.id,
        action="seed.assign_warehouses",
        entity_type="seed",
        entity_id=seed.id,
        new_value={"warehouse_ids": [str(w) for w in unique_ids]},
    )
    await db.flush()
    return await list_seed_warehouses(db, seed_id)


async def remove_seed_warehouse(
    db: AsyncSession, *, admin: User, seed_id: uuid.UUID, warehouse_id: uuid.UUID
) -> None:
    seed = await db.get(Seed, seed_id)
    if seed is None:
        raise NotFoundError("Seed not found")
    result = await db.execute(
        delete(SeedWarehouse).where(
            SeedWarehouse.seed_id == seed_id, SeedWarehouse.warehouse_id == warehouse_id
        )
    )
    if result.rowcount == 0:
        raise NotFoundError("Warehouse assignment not found for this seed")
    if seed.warehouse_id == warehouse_id:
        remaining = (
            await db.execute(select(SeedWarehouse.warehouse_id).where(SeedWarehouse.seed_id == seed_id))
        ).scalars().first()
        seed.warehouse_id = remaining
    await audit_service.record(
        db,
        actor_id=admin.id,
        action="seed.remove_warehouse",
        entity_type="seed",
        entity_id=seed.id,
        old_value={"warehouse_id": str(warehouse_id)},
    )
    await db.flush()


async def create_seed(db: AsyncSession, *, admin: User, **fields) -> Seed:
    warehouse_ids = fields.pop("warehouse_ids", None)
    if warehouse_ids:
        warehouse_ids = list(dict.fromkeys(warehouse_ids))
        if fields.get("warehouse_id") is None:
            fields["warehouse_id"] = warehouse_ids[0]
    elif fields.get("warehouse_id") is not None:
        warehouse_ids = [fields["warehouse_id"]]
    else:
        warehouse_ids = []

    if "image_url" in fields and fields["image_url"] is not None:
        raw_img = str(fields["image_url"]).strip()
        fields["image_url"] = raw_img or None
    seed = Seed(**fields)
    db.add(seed)
    await db.flush()

    for wid in warehouse_ids:
        wh = await db.get(Warehouse, wid)
        if wh and wh.is_active:
            db.add(SeedWarehouse(seed_id=seed.id, warehouse_id=wid))
    await db.flush()

    await notification_service.notify_super_admins(
        db,
        actor=admin,
        title="New seed added",
        message=f"{admin.name} added seed '{seed.name}'.",
        type_=NotificationType.INFO,
        reference_type="seed",
        reference_id=seed.id,
    )
    await audit_service.record(db, actor_id=admin.id, action="seed.create", entity_type="seed", entity_id=seed.id)
    if seed.is_active and Decimal(str(seed.stock_kg)) < sms_service.LOW_STOCK_THRESHOLD_KG:
        sms_service.enqueue_low_stock_alert(
            db, seed_id=seed.id, seed_name=seed.name, stock_kg=Decimal(str(seed.stock_kg))
        )
    return seed


async def update_seed(db: AsyncSession, *, admin: User, seed_id: uuid.UUID, **fields) -> Seed:
    seed = (
        await db.execute(select(Seed).where(Seed.id == seed_id).with_for_update())
    ).scalar_one_or_none()
    if seed is None:
        raise NotFoundError("Seed not found")
    previous_stock = Decimal(str(seed.stock_kg))

    warehouse_ids_provided = "warehouse_ids" in fields
    warehouse_ids = fields.pop("warehouse_ids", None)

    for k, v in fields.items():
        if k == "image_url" and v is not None:
            cleaned = str(v).strip()
            seed.image_url = cleaned or None
        elif v is not None:
            setattr(seed, k, v)

    if warehouse_ids_provided and warehouse_ids is not None:
        warehouse_ids = list(dict.fromkeys(warehouse_ids))
        await db.execute(delete(SeedWarehouse).where(SeedWarehouse.seed_id == seed_id))
        for wid in warehouse_ids:
            wh = await db.get(Warehouse, wid)
            if wh and wh.is_active:
                db.add(SeedWarehouse(seed_id=seed.id, warehouse_id=wid))
        if "warehouse_id" not in fields:
            seed.warehouse_id = warehouse_ids[0] if warehouse_ids else None
    elif "warehouse_id" in fields and fields["warehouse_id"] is not None:
        wid = fields["warehouse_id"]
        existing = await db.execute(
            select(SeedWarehouse).where(SeedWarehouse.seed_id == seed_id, SeedWarehouse.warehouse_id == wid)
        )
        if not existing.scalar_one_or_none():
            wh = await db.get(Warehouse, wid)
            if wh and wh.is_active:
                db.add(SeedWarehouse(seed_id=seed_id, warehouse_id=wid))

    await notification_service.notify_super_admins(
        db,
        actor=admin,
        title="Seed inventory updated",
        message=f"{admin.name} updated seed '{seed.name}' (stock: {seed.stock_kg} kg).",
        type_=NotificationType.INFO,
        reference_type="seed",
        reference_id=seed.id,
    )
    await audit_service.record(db, actor_id=admin.id, action="seed.update", entity_type="seed", entity_id=seed.id)
    await db.flush()
    current_stock = Decimal(str(seed.stock_kg))
    if seed.is_active and sms_service.is_low_stock_transition(previous_stock, current_stock):
        sms_service.enqueue_low_stock_alert(
            db, seed_id=seed.id, seed_name=seed.name, stock_kg=current_stock
        )
    return seed


async def delete_seed(
    db: AsyncSession, *, admin: User, seed_id: uuid.UUID, reason: str
) -> None:
    seed = await db.get(Seed, seed_id)
    if seed is None:
        raise NotFoundError("Seed not found")
    seed.is_active = False  # soft delete — preserves purchase history integrity
    await notification_service.notify_super_admins(
        db,
        actor=admin,
        title="Seed removed",
        message=f"{admin.name} deactivated seed '{seed.name}'.",
        type_=NotificationType.WARNING,
        reference_type="seed",
        reference_id=seed.id,
    )
    await audit_service.record(
        db,
        actor_id=admin.id,
        action="seed.delete",
        entity_type="seed",
        entity_id=seed.id,
        new_value={"reason": reason},
    )
    await db.flush()


async def purchase_seeds(
    db: AsyncSession,
    *,
    farmer: User,
    seed_id: uuid.UUID,
    quantity_kg: Decimal,
    warehouse_id: uuid.UUID | None,
    payment_method: str | None,
    upi_id: str | None,
    grade: str | None = None,
    pickup_date=None,
) -> SeedPurchase:
    # 1. Lock the seed row — FOR UPDATE, confirmed present in the legacy
    #    `purchase_seeds` RPC's migrations. Any other concurrent purchase
    #    of this seed blocks here until this transaction commits/rolls back.
    result = await db.execute(select(Seed).where(Seed.id == seed_id).with_for_update())
    seed = result.scalar_one_or_none()
    if seed is None:
        raise NotFoundError("Seed not found")
    if not seed.is_active:
        raise ConflictError("This seed is no longer available for purchase")

    # 2. Validate max order quantity limit if configured.
    if seed.max_order_quantity_kg is not None and quantity_kg > Decimal(str(seed.max_order_quantity_kg)):
        raise ValidationError(
            f"Requested quantity {quantity_kg} kg exceeds maximum allowed order quantity of {seed.max_order_quantity_kg} kg",
            details={"max_order_quantity_kg": str(seed.max_order_quantity_kg), "requested_kg": str(quantity_kg)},
        )

    # 3. Determine unit price based on grade (A, B, C) with fallback to base price_per_kg.
    unit_price = Decimal(str(seed.price_per_kg))
    normalized_grade = None
    if grade:
        g = grade.strip().upper()
        if g == "A":
            unit_price = Decimal(str(seed.price_grade_a)) if seed.price_grade_a is not None else unit_price
        elif g == "B":
            unit_price = Decimal(str(seed.price_grade_b)) if seed.price_grade_b is not None else unit_price
        elif g == "C":
            unit_price = Decimal(str(seed.price_grade_c)) if seed.price_grade_c is not None else unit_price
        else:
            raise ValidationError(f"Invalid grade '{grade}'. Must be 'A', 'B', or 'C'.")
        normalized_grade = g

    # 3.5 Validate warehouse assignment.
    assigned_wh_ids = (
        await db.execute(select(SeedWarehouse.warehouse_id).where(SeedWarehouse.seed_id == seed.id))
    ).scalars().all()

    if assigned_wh_ids:
        if warehouse_id is not None and warehouse_id not in assigned_wh_ids:
            raise ValidationError(
                f"Warehouse '{warehouse_id}' is not assigned to stock seed '{seed.name}'",
                details={"seed_id": str(seed.id), "assigned_warehouses": [str(w) for w in assigned_wh_ids]},
            )
        if warehouse_id is None:
            warehouse_id = seed.warehouse_id if seed.warehouse_id in assigned_wh_ids else assigned_wh_ids[0]
    elif warehouse_id is None:
        warehouse_id = seed.warehouse_id

    if warehouse_id is not None:
        wh = await db.get(Warehouse, warehouse_id)
        if wh is None or not wh.is_active:
            raise NotFoundError(f"Warehouse '{warehouse_id}' not found or inactive")

    # 4. Validate stock.
    if seed.stock_kg < quantity_kg:
        raise InsufficientStockError(
            f"Only {seed.stock_kg} kg of '{seed.name}' remain in stock",
            details={"available_kg": str(seed.stock_kg), "requested_kg": str(quantity_kg)},
        )

    previous_stock = Decimal(str(seed.stock_kg))

    # 5. Move the quantity from sellable stock onto hold until the
    #    order is paid for and collected (or fails and is restocked).
    seed.stock_kg -= quantity_kg
    seed.on_hold_kg = (seed.on_hold_kg or Decimal("0")) + quantity_kg
    current_stock = Decimal(str(seed.stock_kg))
    if sms_service.is_low_stock_transition(previous_stock, current_stock):
        sms_service.enqueue_low_stock_alert(
            db, seed_id=seed.id, seed_name=seed.name, stock_kg=current_stock
        )

    # 6. Insert purchase (Decimal arithmetic throughout — Master Plan §20).
    total_amount = (unit_price * quantity_kg).quantize(Decimal("0.01"))
    purchase = SeedPurchase(
        farmer_id=farmer.id,
        seed_id=seed.id,
        warehouse_id=warehouse_id,
        quantity_kg=quantity_kg,
        price_per_kg=unit_price,
        total_amount=total_amount,
        payment_method=payment_method,
        upi_id=upi_id,
        grade=normalized_grade,
        pickup_date=pickup_date,
        payment_status=PaymentStatus.PENDING,
        invoice_number=_generate_invoice_number("SP"),
    )
    db.add(purchase)
    await db.flush()

    # 5. Insert ledger transaction (debit — money leaving the farmer's side).
    db.add(
        Transaction(
            reference_type=TransactionReferenceType.SEED_PURCHASE,
            reference_id=purchase.id,
            farmer_id=farmer.id,
            amount=total_amount,
            direction=TransactionDirection.DEBIT,
            status=TransactionStatus.PENDING,
            description=f"Seed purchase: {seed.name} ({quantity_kg} kg)",
            invoice_number=purchase.invoice_number,
        )
    )

    # 6. Notify.
    await notification_service.notify_user(
        db,
        user_id=farmer.id,
        title="Seed purchase submitted",
        message=f"Your purchase of {quantity_kg} kg of {seed.name} is pending payment confirmation.",
        type_=NotificationType.INFO,
        reference_type="seed_purchase",
        reference_id=purchase.id,
    )
    await notification_service.notify_seed_purchase_reviewers(
        db,
        farmer_id=farmer.id,
        warehouse_id=warehouse_id,
        purchase_id=purchase.id,
        title="New stock purchase",
        message="A farmer submitted a stock purchase. Review required. Tap to view.",
        exclude_user_ids=[farmer.id],
    )

    # 7. Audit.
    await audit_service.record(
        db,
        actor_id=farmer.id,
        action="seed_purchase.create",
        entity_type="seed_purchase",
        entity_id=purchase.id,
        new_value={"seed_id": str(seed.id), "quantity_kg": str(quantity_kg), "total_amount": str(total_amount)},
    )

    # 8. COMMIT happens at the request boundary (app.core.database.get_db) —
    #    no partial writes: if anything above raises, the whole request's
    #    transaction rolls back.
    await db.flush()
    return purchase


def _build_purchase_request_hash(
    *,
    seed_id: uuid.UUID,
    quantity_kg: Decimal,
    warehouse_id: uuid.UUID | None,
    payment_method: str | None,
    upi_id: str | None,
    grade: str | None,
    pickup_date,
) -> str:
    payload = {
        "seed_id": str(seed_id),
        "quantity_kg": str(Decimal(str(quantity_kg)).normalize()),
        "warehouse_id": str(warehouse_id) if warehouse_id else None,
        "payment_method": payment_method,
        "upi_id": upi_id,
        "grade": grade,
        "pickup_date": pickup_date.isoformat() if hasattr(pickup_date, "isoformat") else pickup_date,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _build_purchase_receipt(purchase: SeedPurchase, seed_name: str, warehouse_name: str | None) -> dict:
    from app.services import farmer_app_service

    return {
        "order_id": str(purchase.id),
        "invoice_number": purchase.invoice_number,
        "seed_name": seed_name,
        "quantity_kg": float(purchase.quantity_kg),
        "grade": purchase.grade,
        "warehouse_id": str(purchase.warehouse_id) if purchase.warehouse_id else None,
        "warehouse_name": warehouse_name,
        "pickup_date": purchase.pickup_date.isoformat() if purchase.pickup_date else None,
        "price_per_kg": float(purchase.price_per_kg),
        "total_amount": float(purchase.total_amount),
        "payment_status": (
            purchase.payment_status.value
            if hasattr(purchase.payment_status, "value")
            else str(purchase.payment_status)
        ),
        "payment_status_label": farmer_app_service.payment_status_label(
            purchase.payment_status, purchase.payment_method
        ),
    }


async def purchase_seeds_idempotent(
    db: AsyncSession,
    *,
    farmer: User,
    seed_id: uuid.UUID,
    quantity_kg: Decimal,
    warehouse_id: uuid.UUID | None,
    payment_method: str | None,
    upi_id: str | None,
    idempotency_key: str,
    grade: str | None = None,
    pickup_date: date | None = None,
) -> tuple[SeedPurchase, dict[str, object]]:
    """Serialize duplicate client retries cleanly using a per-(user, key)
    PostgreSQL advisory transaction lock plus persistent IdempotencyRecord."""
    key = idempotency_key.strip()
    if not key or len(key) > 128:
        raise ValidationError("Idempotency-Key must contain 1 to 128 characters")

    lock_key = int.from_bytes(
        hashlib.sha256(f"idemp:seed_purchase:{farmer.id}:{key}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    await db.execute(select(func.pg_advisory_xact_lock(bindparam("lk", lock_key))))

    request_hash = _build_purchase_request_hash(
        seed_id=seed_id,
        quantity_kg=quantity_kg,
        warehouse_id=warehouse_id,
        payment_method=payment_method,
        upi_id=upi_id,
        grade=grade,
        pickup_date=pickup_date,
    )

    record = (
        await db.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.user_id == farmer.id,
                IdempotencyRecord.idempotency_key == key,
            )
        )
    ).scalar_one_or_none()

    if record is not None:
        if record.operation != "seed_purchase" or record.request_hash != request_hash:
            raise ConflictError("Idempotency-Key was already used for a different request")
        order_id = record.response_data.get("order_id")
        if not isinstance(order_id, str):
            raise ConflictError("Stored idempotency response is invalid")
        order = await db.get(SeedPurchase, uuid.UUID(order_id))
        if order is None:
            raise ConflictError("Stored seed purchase is no longer available")
        return order, record.response_data

    order = await purchase_seeds(
        db,
        farmer=farmer,
        seed_id=seed_id,
        quantity_kg=quantity_kg,
        warehouse_id=warehouse_id,
        payment_method=payment_method,
        upi_id=upi_id,
        grade=grade,
        pickup_date=pickup_date,
    )
    order.idempotency_key = key

    seed = await db.get(Seed, order.seed_id)
    receipt_wh = await db.get(Warehouse, order.warehouse_id) if order.warehouse_id else None
    response_data = _build_purchase_receipt(
        order,
        seed.name if seed else "",
        receipt_wh.name if receipt_wh else None,
    )

    db.add(
        IdempotencyRecord(
            user_id=farmer.id,
            idempotency_key=key,
            operation="seed_purchase",
            request_hash=request_hash,
            response_code=201,
            response_data=response_data,
        )
    )
    await db.flush()
    return order, response_data


async def list_purchases_for_actor(db: AsyncSession, *, actor: User, params: PageParams) -> tuple[list[SeedPurchase], int]:
    filters = []
    if actor.role.value == "farmer":
        filters.append(SeedPurchase.farmer_id == actor.id)
    if params.status and params.status.strip():
        filters.append(func.lower(cast(SeedPurchase.payment_status, String)) == params.status.strip().lower())
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        seed_ids = select(Seed.id).where(
            or_(Seed.name.ilike(like), Seed.variety.ilike(like), Seed.crop_type.ilike(like))
        )
        filters.append(
            or_(
                SeedPurchase.invoice_number.ilike(like),
                SeedPurchase.transaction_id.ilike(like),
                SeedPurchase.payment_method.ilike(like),
                SeedPurchase.farmer_id.in_(farmer_ids),
                SeedPurchase.seed_id.in_(seed_ids),
            )
        )

    query = select(SeedPurchase).where(*filters)
    count_query = select(func.count()).select_from(SeedPurchase).where(*filters)
    if actor.role.value != "farmer":
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=SeedPurchase.farmer_id
        )

    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {
            "invoice_number": SeedPurchase.invoice_number,
            "quantity_kg": SeedPurchase.quantity_kg,
            "price_per_kg": SeedPurchase.price_per_kg,
            "total_amount": SeedPurchase.total_amount,
            "payment_status": SeedPurchase.payment_status,
            "created_at": SeedPurchase.created_at,
        },
        params,
        SeedPurchase.created_at,
        tie_breaker=SeedPurchase.created_at,
    )
    query = query.order_by(*order_by).offset((params.page - 1) * params.page_size).limit(params.page_size)
    rows = (await db.execute(query)).scalars().all()
    return list(rows), total


async def update_purchase_status(
    db: AsyncSession, *, admin: User, purchase_id: uuid.UUID, new_status: PaymentStatus
) -> SeedPurchase:
    result = await db.execute(select(SeedPurchase).where(SeedPurchase.id == purchase_id).with_for_update())
    purchase = result.scalar_one_or_none()
    if purchase is None:
        raise NotFoundError("Seed purchase not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=admin, farmer_id=purchase.farmer_id)
    old_status = purchase.payment_status
    if old_status == new_status:
        return purchase
    if old_status != PaymentStatus.PENDING and new_status != old_status:
        raise ConflictError(f"A {old_status.value} purchase cannot be moved to {new_status.value}")
    purchase.payment_status = new_status

    if old_status == PaymentStatus.PENDING and new_status != PaymentStatus.PENDING:
        seed = (await db.execute(select(Seed).where(Seed.id == purchase.seed_id).with_for_update())).scalar_one()
        seed.on_hold_kg = max(Decimal("0"), (seed.on_hold_kg or Decimal("0")) - purchase.quantity_kg)
        if new_status == PaymentStatus.FAILED:
            seed.stock_kg += purchase.quantity_kg

    txn_status_map = {
        PaymentStatus.PAID: TransactionStatus.COMPLETED,
        PaymentStatus.FAILED: TransactionStatus.FAILED,
    }
    if new_status in txn_status_map:
        await db.execute(
            Transaction.__table__.update()
            .where(
                Transaction.reference_type == TransactionReferenceType.SEED_PURCHASE,
                Transaction.reference_id == purchase.id,
            )
            .values(status=txn_status_map[new_status])
        )

    await notification_service.notify_user(
        db,
        user_id=purchase.farmer_id,
        title="Seed purchase status updated",
        message=f"Your seed order {purchase.invoice_number} (₹{purchase.total_amount}) is now {new_status.value}.",
        type_=NotificationType.SUCCESS if new_status == PaymentStatus.PAID else NotificationType.WARNING,
        reference_type="seed_purchase",
        reference_id=purchase.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=admin,
        title="Seed purchase status updated",
        message=f"{admin.name} marked seed order {purchase.invoice_number} (₹{purchase.total_amount}) as {new_status.value}.",
        type_=NotificationType.SUCCESS if new_status == PaymentStatus.PAID else NotificationType.WARNING,
        reference_type="seed_purchase",
        reference_id=purchase.id,
    )
    await audit_service.record(
        db,
        actor_id=admin.id,
        action="seed_purchase.status_update",
        entity_type="seed_purchase",
        entity_id=purchase.id,
        old_value={"payment_status": old_status.value},
        new_value={"payment_status": new_status.value},
    )
    await db.flush()
    return purchase


async def list_seeds_filtered(
    db: AsyncSession,
    *,
    q: str | None = None,
    crop_type: str | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    warehouse_id: uuid.UUID | None = None,
    in_stock_only: bool = False,
) -> list[Seed]:
    query = select(Seed).where(Seed.is_active.is_(True))
    if q:
        pattern = f"%{q.strip()}%"
        query = query.where(Seed.name.ilike(pattern) | Seed.variety.ilike(pattern))
    if crop_type and crop_type.lower() != "all":
        query = query.where(func.lower(Seed.crop_type) == crop_type.lower())
    if min_price is not None:
        query = query.where(Seed.price_per_kg >= min_price)
    if max_price is not None:
        query = query.where(Seed.price_per_kg <= max_price)
    if warehouse_id is not None:
        query = query.where(
            (Seed.warehouse_id == warehouse_id)
            | (Seed.id.in_(select(SeedWarehouse.seed_id).where(SeedWarehouse.warehouse_id == warehouse_id)))
        )
    if in_stock_only:
        query = query.where(Seed.stock_kg > 0)
    return list((await db.execute(query.order_by(Seed.name))).scalars().all())
