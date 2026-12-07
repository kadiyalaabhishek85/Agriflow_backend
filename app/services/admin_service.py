"""
Admin service (Master Plan Module 11 — replaces the rest of admin-api +
admin-create-user).

`create_manager` / `reset_password` mirror the verified CORRECT pattern
already used by the legacy `admin-create-user` function: the actor's
role is checked server-side (via the `require_role(SUPER_ADMIN)`
dependency at the router layer) before anything happens — this is the
one Edge Function in the legacy system that already did identity
derivation right (Master Plan §1.1 / §1.5).
"""
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import String, cast, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.security import hash_password
from app.models.crop import Crop, FarmVisit
from app.models.enums import (
    BookingStatus,
    CropStatus,
    GrainSaleStatus,
    PaymentStatus,
    TransactionStatus,
    UserRole,
    UserStatus,
)
from app.models.grain import GrainSale
from app.models.ledger import AuditLog, Transaction
from app.models.seed import Seed, SeedPurchase
from app.models.user import StaffProfile, User
from app.models.warehouse import BookingSlot, Warehouse
from app.schemas.common import PageParams
from app.services import audit_service, auth_service, region_scope


async def create_manager(
    db: AsyncSession,
    *,
    creator: User,
    name: str,
    phone: str,
    email: str | None,
    password: str,
    role: UserRole,
    assigned_region: str | None,
    department: str | None,
) -> User:
    existing = await db.execute(select(User).where(User.phone == phone))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("An account with this phone number already exists")

    user = User(
        name=name,
        phone=phone,
        email=email,
        password_hash=hash_password(password),
        role=role,
        status=UserStatus.ACTIVE,  # staff accounts are active immediately, no approval gate
        first_login=True,
    )
    db.add(user)
    await db.flush()
    db.add(StaffProfile(user_id=user.id, assigned_region=assigned_region, department=department))

    await audit_service.record(
        db, actor_id=creator.id, action="manager.create", entity_type="user", entity_id=user.id,
        new_value={"role": role.value},
    )
    await db.flush()
    return user


async def list_managers(db: AsyncSession, *, params: PageParams) -> tuple[list[User], int]:
    filters = [User.role.in_([UserRole.MANAGER, UserRole.SUPER_ADMIN])]
    if params.status and params.status.strip():
        filters.append(func.lower(cast(User.status, String)) == params.status.strip().lower())
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        staff_user_ids = select(StaffProfile.user_id).where(
            or_(StaffProfile.department.ilike(like), StaffProfile.assigned_region.ilike(like))
        )
        filters.append(
            or_(
                User.name.ilike(like),
                User.phone.ilike(like),
                User.email.ilike(like),
                User.id.in_(staff_user_ids),
            )
        )

    query = select(User).where(*filters).options(selectinload(User.staff_profile))
    count_query = select(func.count()).select_from(User).where(*filters)
    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {"name": User.name, "phone": User.phone, "email": User.email, "status": User.status, "created_at": User.created_at},
        params,
        User.created_at,
        tie_breaker=User.created_at,
    )
    query = query.order_by(*order_by).offset((params.page - 1) * params.page_size).limit(params.page_size)
    rows = (await db.execute(query)).scalars().all()
    return list(rows), total


async def update_manager(
    db: AsyncSession,
    *,
    actor: User,
    manager_id: uuid.UUID,
    **fields,
) -> User:
    result = await db.execute(
        select(User).where(User.id == manager_id).options(selectinload(User.staff_profile))
    )
    manager = result.scalar_one_or_none()
    if manager is None or manager.role not in (UserRole.MANAGER, UserRole.SUPER_ADMIN):
        raise NotFoundError("Manager not found")

    user_fields = {"name", "phone", "email"}
    profile_fields = {"assigned_region", "department"}

    if "phone" in fields and fields["phone"] is not None and fields["phone"] != manager.phone:
        existing = await db.execute(select(User).where(User.phone == fields["phone"], User.id != manager.id))
        if existing.scalar_one_or_none() is not None:
            raise ConflictError("An account with this phone number already exists")

    old_val = {"name": manager.name, "phone": manager.phone}
    for k, v in fields.items():
        if v is not None:
            if k in user_fields:
                setattr(manager, k, v)
            elif k in profile_fields:
                if manager.staff_profile is None:
                    manager.staff_profile = StaffProfile(user_id=manager.id)
                    db.add(manager.staff_profile)
                setattr(manager.staff_profile, k, v)

    await audit_service.record(
        db,
        actor_id=actor.id,
        action="manager.update",
        entity_type="user",
        entity_id=manager.id,
        old_value=old_val,
        new_value={"name": manager.name, "phone": manager.phone},
    )
    await db.flush()
    await db.refresh(manager, ["staff_profile"])
    return manager


async def update_manager_status(db: AsyncSession, *, actor: User, manager_id: uuid.UUID, new_status: UserStatus) -> User:
    manager = await db.get(User, manager_id)
    if manager is None or manager.role not in (UserRole.MANAGER, UserRole.SUPER_ADMIN):
        raise NotFoundError("Manager not found")
    old_status = manager.status
    manager.status = new_status
    await audit_service.record(
        db, actor_id=actor.id, action="manager.status_update", entity_type="user", entity_id=manager.id,
        old_value={"status": old_status.value}, new_value={"status": new_status.value},
    )
    await db.flush()
    return manager


async def reset_manager_password(db: AsyncSession, *, actor: User, manager_id: uuid.UUID, new_password: str) -> None:
    """super_admin only — enforced at the router via require_role, mirroring
    the one legacy Edge Function that already did this correctly."""
    manager = await db.get(User, manager_id)
    if manager is None:
        raise NotFoundError("Manager not found")
    manager.password_hash = hash_password(new_password)
    await auth_service.revoke_all_sessions(db, user_id=manager.id)
    await audit_service.record(
        db, actor_id=actor.id, action="manager.password_reset", entity_type="user", entity_id=manager.id,
    )
    await db.flush()


async def list_audit_logs(
    db: AsyncSession, *, params: PageParams, role: UserRole | None = None
) -> tuple[list[AuditLog], int]:
    filters = []
    if role is not None:
        filters.append(AuditLog.user_id.in_(select(User.id).where(User.role == role)))
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        user_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        filters.append(
            or_(
                AuditLog.action.ilike(like),
                AuditLog.entity_type.ilike(like),
                AuditLog.details.ilike(like),
                AuditLog.user_id.in_(user_ids),
            )
        )

    query = select(AuditLog).where(*filters)
    count_query = select(func.count()).select_from(AuditLog).where(*filters)
    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {"created_at": AuditLog.created_at, "action": AuditLog.action, "entity_type": AuditLog.entity_type},
        params,
        AuditLog.created_at,
        tie_breaker=AuditLog.created_at,
    )
    query = (
        query.order_by(*order_by)
        .offset((params.page - 1) * params.page_size)
        .limit(params.page_size)
    )
    rows = list((await db.execute(query)).scalars().all())
    actor_ids = {row.user_id for row in rows if row.user_id is not None}
    if actor_ids:
        actor_rows = (
            await db.execute(select(User.id, User.name, User.role).where(User.id.in_(actor_ids)))
        ).all()
        actor_map = {uid: (uname, urole) for uid, uname, urole in actor_rows}
        for row in rows:
            if row.user_id in actor_map:
                uname, urole = actor_map[row.user_id]
                role_val = urole.value if hasattr(urole, "value") else urole
                row.actor_name = uname
                row.name = uname
                row.actor_role = role_val
                row.role = role_val
    return rows, total


async def get_dashboard(db: AsyncSession) -> dict:
    """Every scalar the operational dashboard needs in ONE round trip.

    The legacy admin dashboard issued 13 sequential queries and the first
    pass of this service issued 6; on a pooled/remote Postgres that is
    13x (resp. 6x) the network latency before the page can render, which
    is what put the dashboard over the 2s budget.
    """
    month_start = date.today().replace(day=1)
    today = date.today()
    window_start = today - timedelta(days=6)

    login_grouped = (
        select(
            cast(func.date(AuditLog.created_at), String).label("day"),
            func.count().label("cnt"),
        )
        .where(AuditLog.action == "user.login", func.date(AuditLog.created_at) >= window_start)
        .group_by(func.date(AuditLog.created_at))
        .subquery()
    )
    reg_grouped = (
        select(
            cast(func.date(User.created_at), String).label("day"),
            func.count().label("cnt"),
        )
        .where(User.role == UserRole.FARMER, func.date(User.created_at) >= window_start)
        .group_by(func.date(User.created_at))
        .subquery()
    )
    crop_grouped = (
        select(
            Crop.crop_type.label("crop_type"),
            func.count(Crop.id).label("cnt"),
            func.coalesce(func.sum(Crop.acres), 0).label("acres"),
        )
        .where(Crop.deleted_at.is_(None))
        .group_by(Crop.crop_type)
        .subquery()
    )

    row = (
        await db.execute(
            select(
                select(func.count())
                .select_from(User)
                .where(User.role == UserRole.FARMER)
                .scalar_subquery()
                .label("total_farmers"),
                select(func.count())
                .select_from(User)
                .where(User.role == UserRole.FARMER, User.status == UserStatus.ACTIVE)
                .scalar_subquery()
                .label("active_farmers"),
                select(func.count())
                .select_from(User)
                .where(User.role == UserRole.FARMER, User.status == UserStatus.PENDING)
                .scalar_subquery()
                .label("pending_farmer_approvals"),
                select(func.count())
                .select_from(User)
                .where(User.role == UserRole.MANAGER)
                .scalar_subquery()
                .label("total_managers"),
                select(func.count())
                .select_from(BookingSlot)
                .where(
                    BookingSlot.status.in_(
                        [BookingStatus.PENDING, BookingStatus.CONFIRMED, BookingStatus.DELIVERED]
                    )
                )
                .scalar_subquery()
                .label("active_bookings"),
                select(func.count())
                .select_from(GrainSale)
                .where(GrainSale.status.in_([GrainSaleStatus.PENDING, GrainSaleStatus.RECEIVED]))
                .scalar_subquery()
                .label("pending_grain_sales"),
                select(func.coalesce(func.sum(Seed.stock_kg), 0))
                .scalar_subquery()
                .label("total_seed_stock_kg"),
                select(func.coalesce(func.sum(Warehouse.current_load_kg), 0))
                .scalar_subquery()
                .label("warehouse_inventory_kg"),
                select(func.coalesce(func.sum(GrainSale.good_material_kg), 0))
                .where(
                    GrainSale.status.in_(
                        [GrainSaleStatus.RECEIVED, GrainSaleStatus.APPROVED, GrainSaleStatus.PAID]
                    ),
                    GrainSale.updated_at >= month_start,
                )
                .scalar_subquery()
                .label("procurement_mtd_kg"),
                select(func.coalesce(func.sum(SeedPurchase.total_amount), 0))
                .where(
                    SeedPurchase.payment_status == PaymentStatus.PAID,
                    SeedPurchase.created_at >= month_start,
                )
                .scalar_subquery()
                .label("revenue_mtd"),
                select(func.coalesce(func.sum(GrainSale.total_amount), 0))
                .where(GrainSale.status == GrainSaleStatus.PAID, GrainSale.updated_at >= month_start)
                .scalar_subquery()
                .label("procurement_cost_mtd"),
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.status == TransactionStatus.PENDING)
                .scalar_subquery()
                .label("pending_payments"),
                select(func.count())
                .select_from(Crop)
                .where(Crop.status == CropStatus.GROWING)
                .scalar_subquery()
                .label("active_crops"),
                select(func.count())
                .select_from(FarmVisit)
                .where(FarmVisit.scheduled_date == today)
                .scalar_subquery()
                .label("visits_today"),
                select(
                    func.coalesce(
                        func.json_agg(func.json_build_object("day", login_grouped.c.day, "cnt", login_grouped.c.cnt)),
                        literal_column("'[]'::json"),
                    )
                )
                .select_from(login_grouped)
                .scalar_subquery()
                .label("login_rows"),
                select(
                    func.coalesce(
                        func.json_agg(func.json_build_object("day", reg_grouped.c.day, "cnt", reg_grouped.c.cnt)),
                        literal_column("'[]'::json"),
                    )
                )
                .select_from(reg_grouped)
                .scalar_subquery()
                .label("reg_rows"),
                select(
                    func.coalesce(
                        func.json_agg(
                            func.json_build_object(
                                "crop_type",
                                crop_grouped.c.crop_type,
                                "cnt",
                                crop_grouped.c.cnt,
                                "acres",
                                crop_grouped.c.acres,
                            )
                        ),
                        literal_column("'[]'::json"),
                    )
                )
                .select_from(crop_grouped)
                .scalar_subquery()
                .label("crop_rows"),
            )
        )
    ).one()

    def _parse_json_list(raw):
        if isinstance(raw, str):
            return json.loads(raw)
        return list(raw) if raw else []

    logins_by_day = {item["day"]: int(item["cnt"]) for item in _parse_json_list(row.login_rows)}
    regs_by_day = {item["day"]: int(item["cnt"]) for item in _parse_json_list(row.reg_rows)}
    activity_7d = [
        {
            "date": (day_iso := (window_start + timedelta(days=offset)).isoformat()),
            "label": (window_start + timedelta(days=offset)).strftime("%a"),
            "logins": int(logins_by_day.get(day_iso, 0)),
            "registrations": int(regs_by_day.get(day_iso, 0)),
        }
        for offset in range(7)
    ]

    crop_distribution = sorted(
        [
            {
                "crop_type": item["crop_type"],
                "count": int(item["cnt"]),
                "total_acres": float(item["acres"]),
            }
            for item in _parse_json_list(row.crop_rows)
        ],
        key=lambda x: x["count"],
        reverse=True,
    )

    return {
        "total_farmers": row.total_farmers,
        "active_farmers": row.active_farmers,
        "pending_farmer_approvals": row.pending_farmer_approvals,
        "total_managers": row.total_managers,
        "active_bookings": row.active_bookings,
        "pending_grain_sales": row.pending_grain_sales,
        "total_seed_stock_kg": Decimal(row.total_seed_stock_kg),
        "warehouse_inventory_kg": Decimal(row.warehouse_inventory_kg),
        "procurement_mtd_kg": Decimal(row.procurement_mtd_kg),
        "revenue_mtd": Decimal(row.revenue_mtd),
        "procurement_cost_mtd": Decimal(row.procurement_cost_mtd),
        "profit_mtd": Decimal(row.revenue_mtd) - Decimal(row.procurement_cost_mtd),
        "pending_payments": row.pending_payments,
        "active_crops": row.active_crops,
        "visits_today": row.visits_today,
        "activity_7d": activity_7d,
        "crop_distribution": crop_distribution,
    }


async def get_monthly_report(
    db: AsyncSession,
    *,
    month: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict:
    """`month` in 'YYYY-MM' form or custom inclusive `start_date`..`end_date` range."""
    if start_date is not None and end_date is not None:
        if end_date < start_date:
            raise ValidationError("end_date must be on or after start_date")
        start = start_date
        end = end_date + timedelta(days=1)
        period_label = f"{start_date.isoformat()} to {end_date.isoformat()}"
    elif month:
        year, mon = (int(p) for p in month.split("-"))
        start = date(year, mon, 1)
        end = date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)
        period_label = month
    else:
        raise ValidationError("Provide either month or both start_date and end_date")

    seed_total = (
        await db.execute(
            select(func.coalesce(func.sum(SeedPurchase.total_amount), 0)).where(
                SeedPurchase.payment_status != PaymentStatus.FAILED,
                SeedPurchase.created_at >= start,
                SeedPurchase.created_at < end,
            )
        )
    ).scalar_one()
    grain_total = (
        await db.execute(
            select(func.coalesce(func.sum(GrainSale.total_amount), 0)).where(
                GrainSale.status == GrainSaleStatus.PAID, GrainSale.created_at >= start, GrainSale.created_at < end
            )
        )
    ).scalar_one()
    bookings = (
        await db.execute(
            select(func.count()).select_from(BookingSlot).where(BookingSlot.created_at >= start, BookingSlot.created_at < end)
        )
    ).scalar_one()
    new_farmers = (
        await db.execute(
            select(func.count())
            .select_from(User)
            .where(User.role == UserRole.FARMER, User.created_at >= start, User.created_at < end)
        )
    ).scalar_one()

    return {
        "month": period_label,
        "total_seed_purchases_amount": Decimal(seed_total),
        "total_grain_sales_amount": Decimal(grain_total),
        "total_bookings": bookings,
        "new_farmers": new_farmers,
    }
