import uuid
from datetime import timedelta

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.crop import DEFAULT_VISIT_MONTHS, VISIT_MONTHS_BY_CROP, Crop, FarmVisit
from app.models.enums import NotificationType, UserRole
from app.models.user import FarmerProfile, User
from app.schemas.common import PageParams
from app.services import audit_service, notification_service, region_scope


async def _get_total_landholding(db: AsyncSession, farmer_id: uuid.UUID) -> float:
    profile = (
        await db.execute(select(FarmerProfile).where(FarmerProfile.user_id == farmer_id))
    ).scalar_one_or_none()
    if profile and profile.acres_of_land:
        return float(profile.acres_of_land)
    return 0.0


async def register_crop(
    db: AsyncSession,
    *,
    farmer: User,
    crop_type: str,
    acres,
    sowing_date,
    crop_name: str | None = None,
    harvest_date=None,
    stage=None,
    notes: str | None = None,
) -> Crop:
    # SSS-008: Validate total crop acreage against farmer's registered landholding
    total_land = await _get_total_landholding(db, farmer.id)
    if total_land > 0:
        active_acres = (
            await db.execute(
                select(func.coalesce(func.sum(Crop.acres), 0.0)).where(
                    Crop.farmer_id == farmer.id,
                    Crop.deleted_at.is_(None),
                )
            )
        ).scalar() or 0.0
        if float(active_acres) + float(acres) > total_land + 0.001:
            from app.core.exceptions import ValidationError

            remaining = max(0.0, total_land - float(active_acres))
            raise ValidationError(
                f"Crop area ({float(acres):.1f} acres) exceeds remaining available land ({remaining:.1f} acres of {total_land:.1f} total registered acres)."
            )

    crop = Crop(
        farmer_id=farmer.id,
        crop_type=crop_type,
        crop_name=crop_name,
        acres=acres,
        sowing_date=sowing_date,
        harvest_date=harvest_date,
        notes=notes,
    )
    if stage is not None:
        crop.stage = stage
    db.add(crop)
    await db.flush()

    # Auto-schedule farm visits — ports the verified logic from
    # agriflow-web/supabase/functions/farmer-api registerCrop exactly
    # (Master Plan Module 5), using the centralized constant instead of a
    # duplicated literal per call site.
    months = VISIT_MONTHS_BY_CROP.get(crop_type, DEFAULT_VISIT_MONTHS)
    for month in months:
        db.add(
            FarmVisit(
                crop_id=crop.id,
                farmer_id=farmer.id,
                visit_month=month,
                scheduled_date=sowing_date + timedelta(days=30 * month),
            )
        )
    await notification_service.notify_permission(
        db,
        permission="visit.read",
        farmer_id=farmer.id,
        title="New crop registered",
        message=f"{farmer.name} registered {acres} acres of {crop_name or crop_type}.",
        type_=NotificationType.INFO,
        reference_type="crop",
        reference_id=crop.id,
        exclude_user_ids=[farmer.id],
    )
    await audit_service.record(db, actor_id=farmer.id, action="crop.register", entity_type="crop", entity_id=crop.id)
    await db.flush()
    return crop


async def list_crops_for_actor(
    db: AsyncSession, *, actor: User, params: PageParams | None = None, include_deleted: bool = False
) -> tuple[list[Crop], int]:
    params = params or PageParams(page=1, page_size=100)
    query = select(Crop)
    count_query = select(func.count()).select_from(Crop)
    if actor.role.value == "farmer":
        query = query.where(Crop.farmer_id == actor.id)
        count_query = count_query.where(Crop.farmer_id == actor.id)
    else:
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=Crop.farmer_id
        )
    if not include_deleted:
        query = query.where(Crop.deleted_at.is_(None))
        count_query = count_query.where(Crop.deleted_at.is_(None))
    if params.status:
        query = query.where(Crop.status == params.status)
        count_query = count_query.where(Crop.status == params.status)
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        search_clause = or_(Crop.crop_type.ilike(like), Crop.crop_name.ilike(like), Crop.farmer_id.in_(farmer_ids))
        query = query.where(search_clause)
        count_query = count_query.where(search_clause)

    total = (await db.execute(count_query)).scalar_one()
    order_by = region_scope.apply_sort_order(
        {
            "crop_type": Crop.crop_type,
            "acres": Crop.acres,
            "sowing_date": Crop.sowing_date,
            "status": Crop.status,
            "created_at": Crop.created_at,
        },
        params,
        Crop.created_at,
        tie_breaker=Crop.created_at,
    )
    query = (
        query.order_by(*order_by)
        .offset((params.page - 1) * params.page_size)
        .limit(params.page_size)
    )
    return list((await db.execute(query)).scalars().all()), total


async def list_visits_for_actor(
    db: AsyncSession, *, actor: User, params: PageParams | None = None
) -> tuple[list[FarmVisit], int]:
    params = params or PageParams(page=1, page_size=100)
    filters = []
    if actor.role.value == "farmer":
        filters.append(FarmVisit.farmer_id == actor.id)
    if params.status and params.status.strip():
        filters.append(func.lower(cast(FarmVisit.status, String)) == params.status.strip().lower())
    if params.search and params.search.strip():
        like = f"%{params.search.strip()}%"
        farmer_ids = select(User.id).where(or_(User.name.ilike(like), User.phone.ilike(like)))
        crop_ids = select(Crop.id).where(or_(Crop.crop_type.ilike(like), Crop.crop_name.ilike(like)))
        filters.append(
            or_(
                FarmVisit.report.ilike(like),
                FarmVisit.notes.ilike(like),
                FarmVisit.diagnosis.ilike(like),
                FarmVisit.farmer_id.in_(farmer_ids),
                FarmVisit.crop_id.in_(crop_ids),
            )
        )

    query = select(FarmVisit).where(*filters)
    count_query = select(func.count()).select_from(FarmVisit).where(*filters)
    if actor.role.value != "farmer":
        query, count_query = await region_scope.apply_farmer_id_region_scope(
            db, query, count_query, actor=actor, farmer_id_col=FarmVisit.farmer_id
        )

    total = (await db.execute(count_query)).scalar_one()
    order_by = (
        (FarmVisit.scheduled_date.asc().nullslast(), FarmVisit.created_at.desc())
        if (params.sort or "created_at") == "created_at" and (params.order or "desc") == "desc"
        else region_scope.apply_sort_order(
            {
                "scheduled_date": FarmVisit.scheduled_date,
                "visit_month": FarmVisit.visit_month,
                "status": FarmVisit.status,
                "created_at": FarmVisit.created_at,
            },
            params,
            FarmVisit.scheduled_date,
            tie_breaker=FarmVisit.created_at,
        )
    )
    query = (
        query.order_by(*order_by)
        .offset((params.page - 1) * params.page_size)
        .limit(params.page_size)
    )
    return list((await db.execute(query)).scalars().all()), total


async def schedule_visit(db: AsyncSession, *, manager: User, visit_id: uuid.UUID, staff_id, scheduled_date) -> FarmVisit:
    visit = await db.get(FarmVisit, visit_id)
    if visit is None:
        raise NotFoundError("Farm visit not found")
    if staff_id is not None:
        visit.staff_id = staff_id
    if scheduled_date is not None:
        visit.scheduled_date = scheduled_date
    await notification_service.notify_super_admins(
        db,
        actor=manager,
        title="Farm visit rescheduled",
        message=f"{manager.name} updated farm visit date to {visit.scheduled_date}.",
        type_=NotificationType.INFO,
        reference_type="farm_visit",
        reference_id=visit.id,
    )
    await audit_service.record(db, actor_id=manager.id, action="visit.schedule", entity_type="farm_visit", entity_id=visit.id)
    await db.flush()
    return visit


async def complete_visit(
    db: AsyncSession,
    *,
    manager: User,
    visit_id: uuid.UUID,
    verified_acres,
    report: str,
    diagnosis: str | None = None,
    recommendation: str | None = None,
    image_path: str | None = None,
    actual_date=None,
) -> FarmVisit:
    from datetime import date

    from app.models.enums import NotificationType, VisitStatus
    from app.services import notification_service

    visit = await db.get(FarmVisit, visit_id)
    if visit is None:
        raise NotFoundError("Farm visit not found")
    visit.status = VisitStatus.COMPLETED
    visit.verified_acres = verified_acres
    visit.report = report
    visit.actual_date = actual_date or visit.actual_date or date.today()
    if diagnosis is not None:
        visit.diagnosis = diagnosis
    if recommendation is not None:
        visit.recommendation = recommendation
    if image_path is not None:
        visit.image_path = image_path

    crop = await db.get(Crop, visit.crop_id)
    crop_label = (crop.crop_name or crop.crop_type) if crop else "your crop"
    await notification_service.notify_user(
        db,
        user_id=visit.farmer_id,
        title="Field inspection",
        message=f"Officer review for {crop_label} is now available.",
        type_=NotificationType.SUCCESS,
        reference_type="farm_visit",
        reference_id=visit.id,
    )
    await notification_service.notify_super_admins(
        db,
        actor=manager,
        title="Farm visit completed",
        message=f"{manager.name} completed farm visit for {crop_label} ({verified_acres} acres verified).",
        type_=NotificationType.SUCCESS,
        reference_type="farm_visit",
        reference_id=visit.id,
    )
    await audit_service.record(db, actor_id=manager.id, action="visit.complete", entity_type="farm_visit", entity_id=visit.id)
    await db.flush()
    return visit


async def list_active_crops(
    db: AsyncSession, *, actor: User | None = None, params: PageParams | None = None
) -> tuple[list[Crop], int]:
    from app.models.enums import CropStatus

    params = params or PageParams(page=1, page_size=100)
    active = (Crop.status == CropStatus.GROWING) & Crop.deleted_at.is_(None)
    base = select(Crop).where(active)
    count_base = select(func.count()).select_from(Crop).where(active)
    if actor is not None:
        base, count_base = await region_scope.apply_farmer_id_region_scope(
            db, base, count_base, actor=actor, farmer_id_col=Crop.farmer_id
        )
    total = (await db.execute(count_base)).scalar_one()
    rows = (
        await db.execute(
            base.order_by(Crop.created_at.desc())
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
        )
    ).scalars().all()
    return list(rows), total


async def create_visit(
    db: AsyncSession,
    *,
    manager: User,
    crop_id: uuid.UUID,
    visit_month: int,
    scheduled_date,
    staff_id: uuid.UUID | None,
) -> FarmVisit:
    from app.core.exceptions import ConflictError
    from app.models.enums import NotificationType
    from app.services import notification_service

    crop = await db.get(Crop, crop_id)
    if crop is None:
        raise NotFoundError("Crop not found")

    existing = await db.execute(
        select(FarmVisit).where(FarmVisit.crop_id == crop_id, FarmVisit.visit_month == visit_month)
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"A month-{visit_month} visit already exists for this crop")

    visit = FarmVisit(
        crop_id=crop_id,
        farmer_id=crop.farmer_id,
        staff_id=staff_id,
        visit_month=visit_month,
        scheduled_date=scheduled_date,
    )
    db.add(visit)
    await db.flush()

    await notification_service.notify_user(
        db,
        user_id=crop.farmer_id,
        title="Farm visit scheduled",
        message=f"A farm visit is scheduled for {scheduled_date} (month {visit_month}).",
        type_=NotificationType.INFO,
        reference_type="farm_visit",
        reference_id=visit.id,
    )
    if staff_id is not None:
        await notification_service.notify_user(
            db,
            user_id=staff_id,
            title="Farm visit assigned",
            message=f"You have been assigned a farm visit on {scheduled_date}.",
            type_=NotificationType.INFO,
            reference_type="farm_visit",
            reference_id=visit.id,
        )
    await notification_service.notify_super_admins(
        db,
        actor=manager,
        title="Farm visit scheduled",
        message=f"{manager.name} scheduled a farm visit for {crop.crop_name or crop.crop_type} on {scheduled_date}.",
        type_=NotificationType.INFO,
        reference_type="farm_visit",
        reference_id=visit.id,
        extra_exclude_ids=[staff_id] if staff_id is not None else None,
    )

    await audit_service.record(
        db, actor_id=manager.id, action="visit.create", entity_type="farm_visit", entity_id=visit.id,
        new_value={"crop_id": str(crop_id), "scheduled_date": str(scheduled_date)},
    )
    await db.flush()
    return visit


async def send_visit_reminders(db: AsyncSession, *, actor: User, days_ahead: int = 2) -> int:
    from datetime import date

    from sqlalchemy import exists

    from app.models.enums import NotificationType, VisitStatus
    from app.models.ledger import Notification
    from app.services import notification_service

    target = date.today() + timedelta(days=days_ahead)

    already_notified = exists().where(
        Notification.reference_type == "farm_visit",
        Notification.reference_id == FarmVisit.id,
        Notification.user_id == FarmVisit.farmer_id,
        Notification.title == "Upcoming farm visit",
    )
    result = await db.execute(
        select(FarmVisit).where(
            FarmVisit.status == VisitStatus.SCHEDULED,
            FarmVisit.scheduled_date == target,
            ~already_notified,
        )
    )
    visits = list(result.scalars().all())

    for visit in visits:
        await notification_service.notify_user(
            db,
            user_id=visit.farmer_id,
            title="Upcoming farm visit",
            message=f"Reminder: your farm visit is scheduled for {visit.scheduled_date}.",
            type_=NotificationType.INFO,
            reference_type="farm_visit",
            reference_id=visit.id,
        )

    if visits:
        await audit_service.record(
            db, actor_id=actor.id if actor else None, action="visit.reminders_sent",
            entity_type="farm_visit", details=f"{len(visits)} reminder(s) for {target}",
        )
    await db.flush()
    return len(visits)


async def get_own_crop(db: AsyncSession, *, farmer: User, crop_id: uuid.UUID) -> Crop:
    """Ownership is part of the lookup itself, so another farmer's crop is
    indistinguishable from a nonexistent one (no existence leak). Returns a
    soft-deleted crop too — read-only history views (inspections) still
    need to resolve it."""
    result = await db.execute(select(Crop).where(Crop.id == crop_id, Crop.farmer_id == farmer.id))
    crop = result.scalar_one_or_none()
    if crop is None:
        raise NotFoundError("Crop not found")
    return crop


async def get_own_active_crop(db: AsyncSession, *, farmer: User, crop_id: uuid.UUID) -> Crop:
    """Like get_own_crop, but rejects a soft-deleted crop — for any action
    that would mutate the crop or attach a new record to it (edit, scan).
    Callers that also do external I/O (e.g. uploading a scan image) should
    call this BEFORE that I/O, so a deleted crop is rejected without
    wasting the upload."""
    from app.core.exceptions import ConflictError

    crop = await get_own_crop(db, farmer=farmer, crop_id=crop_id)
    if crop.deleted_at is not None:
        raise ConflictError("This crop has been deleted and can no longer be edited")
    return crop


async def update_own_crop(db: AsyncSession, *, farmer: User, crop_id: uuid.UUID, updates: dict) -> Crop:
    from app.models.enums import CropStatus

    crop = await get_own_active_crop(db, farmer=farmer, crop_id=crop_id)
    has_comment = "farmer_comment" in updates
    farmer_comment = updates.pop("farmer_comment", None)
    if has_comment:
        # farmer_comment=None means "clear it" (empty string was coerced to None by validator)
        crop.farmer_comment = farmer_comment
    if "lifecycle_status" in updates:
        raw_life = updates.pop("lifecycle_status")
        if raw_life is not None:
            crop.status = raw_life if isinstance(raw_life, CropStatus) else CropStatus(str(raw_life).lower())
    if "stage" in updates and updates["stage"] is not None:
        crop.stage = updates.pop("stage")
    elif "status" in updates and updates["status"] is not None:
        crop.stage = updates.pop("status")
    if "acres" in updates:
        total_land = await _get_total_landholding(db, farmer.id)
        new_acres = float(updates["acres"])
        if total_land > 0:
            other_acres = (
                await db.execute(
                    select(func.coalesce(func.sum(Crop.acres), 0.0)).where(
                        Crop.farmer_id == farmer.id,
                        Crop.id != crop_id,
                        Crop.deleted_at.is_(None),
                    )
                )
            ).scalar() or 0.0
            if other_acres + new_acres > total_land + 0.001:
                from app.core.exceptions import ValidationError

                remaining = max(0.0, total_land - other_acres)
                raise ValidationError(
                    f"Crop area ({new_acres:.1f} acres) exceeds remaining available land ({remaining:.1f} acres of {total_land:.1f} total registered acres)."
                )

    old = {k: str(getattr(crop, k)) for k in updates if hasattr(crop, k)}
    for field, value in updates.items():
        if hasattr(crop, field):
            setattr(crop, field, value)
    if crop.harvest_date and crop.harvest_date < crop.sowing_date:
        from app.core.exceptions import ValidationError

        raise ValidationError("harvest_date cannot be before sowing_date")
    new_val = {k: str(v) for k, v in updates.items()}
    if farmer_comment:
        new_val["farmer_comment"] = farmer_comment
    await notification_service.notify_roles(
        db,
        roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
        title="Farmer crop updated",
        message=f"{farmer.name} updated crop {crop.crop_name or crop.crop_type}.",
        type_=NotificationType.INFO,
        reference_type="crop",
        reference_id=crop.id,
    )
    await audit_service.record(
        db,
        actor_id=farmer.id,
        action="crop.update",
        entity_type="crop",
        entity_id=crop.id,
        old_value=old,
        new_value=new_val,
        details=farmer_comment,
    )
    await db.flush()
    return crop


async def delete_own_crop(db: AsyncSession, *, farmer: User, crop_id: uuid.UUID, reason: str | None = None) -> Crop:
    """Soft delete: the crop, its farm visits/inspections, and any linked
    grain sales are never physically removed — Farmer business records must
    survive deletion for history/audit purposes. Marking `deleted_at` hides
    the crop from active lists (list_crops_for_actor / list_active_crops)
    while `include_closed=True` history views and direct-by-id lookups
    (inspections, audit) still find it. Idempotent: deleting an
    already-deleted crop is a no-op, not an error, so a retried request
    from a flaky mobile connection never surfaces a spurious failure."""
    from datetime import datetime, timezone

    crop = await get_own_crop(db, farmer=farmer, crop_id=crop_id)
    if crop.deleted_at is None:
        crop.deleted_at = datetime.now(timezone.utc)
        await notification_service.notify_roles(
            db,
            roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
            title="Farmer crop closed",
            message=f"{farmer.name} closed crop {crop.crop_name or crop.crop_type}.",
            type_=NotificationType.WARNING,
            reference_type="crop",
            reference_id=crop.id,
        )
        await audit_service.record(
            db,
            actor_id=farmer.id,
            action="crop.delete",
            entity_type="crop",
            entity_id=crop_id,
            new_value={"deletion_reason": reason} if reason else None,
            details=reason,
        )
        await db.flush()
    return crop


async def list_own_visits(
    db: AsyncSession, *, farmer: User, crop_id: uuid.UUID | None = None
) -> list[FarmVisit]:
    query = select(FarmVisit).where(FarmVisit.farmer_id == farmer.id)
    if crop_id is not None:
        query = query.where(FarmVisit.crop_id == crop_id)
    query = query.order_by(FarmVisit.scheduled_date.asc().nullslast(), FarmVisit.created_at.desc())
    return list((await db.execute(query)).scalars().all())


def _visit_month_for(crop: Crop, on_day) -> int:
    months = (on_day - crop.sowing_date).days // 30 + 1
    return max(1, min(6, months))


async def submit_scan(
    db: AsyncSession, *, farmer: User, crop_id: uuid.UUID, image_path: str, notes: str | None
) -> FarmVisit:
    from datetime import date

    from app.models.enums import NotificationType, UserRole, VisitStatus
    from app.services import notification_service

    # Re-check here too (defense in depth) even though the router already
    # calls get_own_active_crop before uploading the image — this function
    # must stay safe to call on its own.
    crop = await get_own_active_crop(db, farmer=farmer, crop_id=crop_id)
    today = date.today()
    visit = FarmVisit(
        crop_id=crop.id,
        farmer_id=farmer.id,
        visit_month=_visit_month_for(crop, today),
        scheduled_date=today,
        actual_date=today,
        status=VisitStatus.PENDING_REVIEW,
        notes=notes,
        image_path=image_path,
    )
    db.add(visit)
    await db.flush()

    await notification_service.notify_roles(
        db,
        roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
        title="Crop scan awaiting review",
        message=f"{farmer.name} submitted a field scan for {crop.crop_name or crop.crop_type}.",
        type_=NotificationType.INFO,
        reference_type="farm_visit",
        reference_id=visit.id,
    )
    await audit_service.record(
        db, actor_id=farmer.id, action="crop.scan", entity_type="farm_visit", entity_id=visit.id
    )
    await db.flush()
    return visit
