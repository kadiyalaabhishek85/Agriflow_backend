"""
Ledger / Transactions service (Master Plan Module 9).

Deliberately read-only from the API's perspective — there is no
`POST /transactions` endpoint. Rows are created only as a side effect of
app.services.purchase_service.purchase_seeds and
app.services.grain_sale_service.pay_grain_sale. This closes off the
class of abuse that exists today in agriflow-web's ledgerService.js,
which writes `transactions` directly from the frontend.
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, InvalidStateTransitionError, NotFoundError, ValidationError
from app.models.enums import (
    NotificationType,
    PaymentStatus,
    TransactionDirection,
    TransactionReferenceType,
    TransactionStatus,
    UserRole,
)
from app.models.ledger import Transaction
from app.models.seed import SeedPurchase
from app.models.user import User
from app.schemas.common import PageParams
from app.services import audit_service, notification_service, region_scope


async def list_transactions_for_actor(
    db: AsyncSession,
    *,
    actor: User,
    params: PageParams,
    reference_type: str | None = None,
    direction: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
) -> tuple[list[Transaction], int]:
    filters = []
    if actor.role.value == "farmer":
        filters.append(Transaction.farmer_id == actor.id)

    if params.status and params.status.strip():
        filters.append(func.lower(cast(Transaction.status, String)) == params.status.strip().lower())
    if reference_type and reference_type.strip():
        filters.append(func.lower(cast(Transaction.reference_type, String)) == reference_type.strip().lower())
    if direction and direction.strip():
        filters.append(func.lower(cast(Transaction.direction, String)) == direction.strip().lower())
    if from_date:
        filters.append(func.date(Transaction.created_at) >= from_date)
    if to_date:
        filters.append(func.date(Transaction.created_at) <= to_date)
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        filters.append(
            or_(
                Transaction.transaction_id.ilike(like),
                Transaction.invoice_number.ilike(like),
                Transaction.description.ilike(like),
                Transaction.farmer_id.in_(farmer_ids),
            )
        )

    query = select(Transaction).where(*filters)
    count_query = select(func.count()).select_from(Transaction).where(*filters)
    if actor.role.value != "farmer":
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=Transaction.farmer_id
        )

    sort_columns = {
        "created_at": Transaction.created_at,
        "amount": Transaction.amount,
        "status": Transaction.status,
        "direction": Transaction.direction,
        "reference_type": Transaction.reference_type,
    }
    sort_col = sort_columns.get((params.sort or "created_at").lower(), Transaction.created_at)
    order_expr = sort_col.asc() if (params.order or "").lower() == "asc" else sort_col.desc()

    total = (await db.execute(count_query)).scalar_one()
    query = (
        query.order_by(order_expr, Transaction.created_at.desc())
        .offset((params.page - 1) * params.page_size)
        .limit(params.page_size)
    )
    rows = (await db.execute(query)).scalars().all()
    return list(rows), total


async def mark_transaction_paid(
    db: AsyncSession,
    *,
    actor: User,
    transaction_id: uuid.UUID,
    description: str | None,
    payment_method: str = "cash",
    upi_id: str | None = None,
    reference_number: str | None = None,
    payment_proof_path: str | None = None,
) -> Transaction:
    result = await db.execute(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
    )
    txn = result.scalar_one_or_none()
    if txn is None:
        raise NotFoundError("Transaction not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=actor, farmer_id=txn.farmer_id)
    if txn.status == TransactionStatus.COMPLETED:
        raise ConflictError("This transaction has already been completed")
    if txn.status == TransactionStatus.FAILED:
        raise InvalidStateTransitionError(
            "A failed transaction cannot be marked completed",
            details={"from": txn.status.value, "to": TransactionStatus.COMPLETED.value},
        )

    txn.status = TransactionStatus.COMPLETED
    txn.payment_method = payment_method
    txn.upi_id = upi_id
    txn.transaction_id = reference_number
    txn.payment_proof_path = payment_proof_path
    if description:
        txn.description = description

    if txn.reference_type == TransactionReferenceType.SEED_PURCHASE and txn.reference_id:
        from app.models.seed import Seed

        purchase = (
            await db.execute(
                select(SeedPurchase).where(SeedPurchase.id == txn.reference_id).with_for_update()
            )
        ).scalar_one_or_none()
        if purchase is not None and purchase.payment_status == PaymentStatus.PENDING:
            purchase.payment_status = PaymentStatus.PAID
            seed = (
                await db.execute(select(Seed).where(Seed.id == purchase.seed_id).with_for_update())
            ).scalar_one_or_none()
            if seed is not None:
                seed.on_hold_kg = max(
                    Decimal("0"), Decimal(seed.on_hold_kg or 0) - Decimal(purchase.quantity_kg)
                )

    await notification_service.notify_user(
        db,
        user_id=txn.farmer_id,
        title="Payment processed",
        message=f"A payment of {txn.amount} has been processed.",
        type_=NotificationType.SUCCESS,
        reference_type="transaction",
        reference_id=txn.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Transaction settled",
        message=f"{actor.name} settled {txn.direction.value} transaction of ₹{txn.amount} ({txn.invoice_number or txn.id}).",
        type_=NotificationType.SUCCESS,
        reference_type="transaction",
        reference_id=txn.id,
    )
    await audit_service.record(
        db, actor_id=actor.id, action="transaction.pay", entity_type="transaction", entity_id=txn.id,
        new_value={
            "status": txn.status.value,
            "amount": str(txn.amount),
            "payment_method": payment_method,
            "reference_number": reference_number,
            "has_payment_proof": payment_proof_path is not None,
        },
    )
    await db.flush()
    return txn


def _generate_bill_invoice_number() -> str:
    return f"INV-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"


async def create_manual_transaction(
    db: AsyncSession,
    *,
    actor: User,
    farmer_id: uuid.UUID,
    amount: Decimal,
    direction: TransactionDirection,
    reference_type: TransactionReferenceType = TransactionReferenceType.BILLING,
    description: str | None = None,
    status: TransactionStatus = TransactionStatus.PENDING,
) -> Transaction:
    if status == TransactionStatus.FAILED:
        raise ValidationError("Manual billing entries cannot be created directly as failed")

    farmer = (
        await db.execute(select(User).where(User.id == farmer_id, User.role == UserRole.FARMER))
    ).scalar_one_or_none()
    if farmer is None:
        raise NotFoundError("Farmer not found")
    await region_scope.ensure_farmer_in_actor_region(db, actor=actor, farmer_id=farmer.id)

    cleaned_description = description.strip() if description and description.strip() else None
    invoice_number = _generate_bill_invoice_number()

    txn = Transaction(
        reference_type=reference_type,
        farmer_id=farmer.id,
        amount=amount,
        direction=direction,
        status=status,
        description=cleaned_description,
        invoice_number=invoice_number,
    )
    db.add(txn)
    await db.flush()

    await notification_service.notify_user(
        db,
        user_id=farmer.id,
        title="New billing entry recorded",
        message=f"A {direction.value} entry of Rs. {amount} ({invoice_number}) has been recorded.",
        type_=NotificationType.INFO,
        reference_type="transaction",
        reference_id=txn.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=actor,
        title="Manual bill recorded",
        message=f"{actor.name} recorded a ₹{amount} {direction.value} bill ({invoice_number}) for {farmer.name}.",
        type_=NotificationType.INFO,
        reference_type="transaction",
        reference_id=txn.id,
    )
    await audit_service.record(
        db,
        actor_id=actor.id,
        action="transaction.create",
        entity_type="transaction",
        entity_id=txn.id,
        new_value={
            "farmer_id": str(farmer.id),
            "amount": str(amount),
            "direction": direction.value,
            "reference_type": reference_type.value,
            "status": status.value,
            "invoice_number": invoice_number,
        },
    )
    await db.flush()
    return txn


async def get_public_stats(db: AsyncSession) -> dict:
    from app.models.crop import Crop
    from app.models.enums import UserRole, UserStatus
    from app.models.seed import Seed
    from app.models.warehouse import Warehouse

    row = (
        await db.execute(
            select(
                select(func.count())
                .select_from(User)
                .where(User.role == UserRole.FARMER, User.status == UserStatus.ACTIVE)
                .scalar_subquery()
                .label("farmers"),
                select(func.count()).select_from(Crop).scalar_subquery().label("crops"),
                select(func.count())
                .select_from(Seed)
                .where(Seed.is_active.is_(True))
                .scalar_subquery()
                .label("seeds"),
                select(func.count())
                .select_from(Warehouse)
                .where(Warehouse.is_active.is_(True))
                .scalar_subquery()
                .label("warehouses"),
            )
        )
    ).one()
    return {
        "farmers": row.farmers,
        "crops": row.crops,
        "seeds": row.seeds,
        "warehouses": row.warehouses,
    }
