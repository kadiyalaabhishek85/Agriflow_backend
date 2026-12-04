"""
Single insertion point for notifications (Master Plan Module 10).

Every module calls one of the functions below instead of inserting directly into
`notifications` or calling `push_service` ad hoc, ensuring consistent in-app +
SSE + FCM push delivery after DB commit.
"""
import uuid
from collections.abc import Iterable

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.dependencies import role_has_permission
from app.core.exceptions import ForbiddenError
from app.models.enums import NotificationType, UserRole, UserStatus
from app.models.ledger import Notification
from app.models.user import User
from app.models.warehouse import Warehouse
from app.services import event_service, push_service, region_scope

logger = structlog.get_logger(__name__)

ADMIN_ALERTS_CHANNEL_ID = "agriflow_alerts"


def _build_push_spec(
    *,
    note: Notification,
    title: str,
    message: str,
    type_: NotificationType,
    reference_type: str | None,
    reference_id: uuid.UUID | None,
    is_staff: bool = False,
) -> push_service.Push:
    is_bank_change = reference_type == "bank_change_request"
    is_seed_purchase = reference_type == "seed_purchase"
    use_admin_channel = is_bank_change or is_seed_purchase or is_staff
    ref_id_str = str(reference_id) if reference_id else ""
    event_key = (
        f"{reference_type}:{ref_id_str}"
        if reference_type and ref_id_str
        else f"notification:{note.id}"
    )

    data: dict[str, str] = {
        "notification_id": str(note.id),
        "type": type_.value,
        "reference_type": reference_type or "",
        "reference_id": ref_id_str,
        "event_key": event_key,
    }
    if use_admin_channel:
        data.update(
            {
                "event_type": reference_type or "notification",
                "channel_id": ADMIN_ALERTS_CHANNEL_ID,
                "title": title,
                "body": message,
            }
        )
    if is_bank_change:
        data.update(
            {
                "request_id": ref_id_str,
                "action_label": "Review request",
                "route": "/bank-change-requests",
            }
        )
    elif is_seed_purchase:
        data.update(
            {
                "purchase_id": ref_id_str,
                "review_required": "true",
                "route": "/seed-purchases",
            }
        )

    return push_service.Push(
        user_id=note.user_id,
        title=title,
        body=message,
        data=data,
        event_key=event_key,
        channel_id=ADMIN_ALERTS_CHANNEL_ID if use_admin_channel else "high_importance_channel",
        data_only=is_bank_change,
    )


async def notify_user(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    title: str,
    message: str,
    type_: NotificationType = NotificationType.INFO,
    reference_type: str | None = None,
    reference_id: uuid.UUID | None = None,
) -> Notification:
    user_role = (
        await db.execute(select(User.role).where(User.id == user_id))
    ).scalar_one_or_none()
    is_staff = user_role in (UserRole.SUPER_ADMIN, UserRole.MANAGER)

    note = Notification(
        user_id=user_id,
        title=title,
        message=message,
        type=type_,
        reference_type=reference_type,
        reference_id=reference_id,
    )
    db.add(note)
    await db.flush()
    push_service.enqueue(
        db,
        _build_push_spec(
            note=note,
            title=title,
            message=message,
            type_=type_,
            reference_type=reference_type,
            reference_id=reference_id,
            is_staff=is_staff,
        ),
    )
    await event_service.publish_to_user(
        user_id,
        event_service.EVENT_NOTIFICATION,
        {
            "id": str(note.id),
            "title": title,
            "message": message,
            "type": type_.value,
            "reference_type": reference_type,
            "reference_id": str(reference_id) if reference_id else None,
        },
    )
    return note


async def _fanout_to_user_ids(
    db: AsyncSession,
    *,
    user_ids: list[uuid.UUID],
    title: str,
    message: str,
    type_: NotificationType = NotificationType.INFO,
    reference_type: str | None = None,
    reference_id: uuid.UUID | None = None,
    staff_alert: bool | None = None,
) -> list[Notification]:
    if not user_ids:
        return []
    role_by_user_id: dict[uuid.UUID, UserRole] = {}
    if staff_alert is None:
        role_rows = (
            await db.execute(select(User.id, User.role).where(User.id.in_(user_ids)))
        ).all()
        role_by_user_id = {uid: role for uid, role in role_rows}

    notes = [
        Notification(
            user_id=uid,
            title=title,
            message=message,
            type=type_,
            reference_type=reference_type,
            reference_id=reference_id,
        )
        for uid in user_ids
    ]
    db.add_all(notes)
    await db.flush()
    for note in notes:
        is_staff = (
            staff_alert
            if staff_alert is not None
            else role_by_user_id.get(note.user_id) in (UserRole.SUPER_ADMIN, UserRole.MANAGER)
        )
        push_service.enqueue(
            db,
            _build_push_spec(
                note=note,
                title=title,
                message=message,
                type_=type_,
                reference_type=reference_type,
                reference_id=reference_id,
                is_staff=is_staff,
            ),
        )
        await event_service.publish_to_user(
            note.user_id,
            event_service.EVENT_NOTIFICATION,
            {
                "id": str(note.id),
                "title": title,
                "message": message,
                "type": type_.value,
                "reference_type": reference_type,
                "reference_id": str(reference_id) if reference_id else None,
            },
        )
    return notes


async def notify_roles(
    db: AsyncSession,
    *,
    roles: list[UserRole],
    title: str,
    message: str,
    type_: NotificationType = NotificationType.INFO,
    reference_type: str | None = None,
    reference_id: uuid.UUID | None = None,
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[Notification]:
    """Fan-out to every active user with one of the given roles."""
    excluded = set(exclude_user_ids or ())
    result = await db.execute(
        select(User.id).where(
            User.role.in_(roles),
            User.status == UserStatus.ACTIVE,
        )
    )
    user_ids = [row[0] for row in result.all() if row[0] not in excluded]
    return await _fanout_to_user_ids(
        db,
        user_ids=user_ids,
        title=title,
        message=message,
        type_=type_,
        reference_type=reference_type,
        reference_id=reference_id,
    )


async def resolve_seed_purchase_recipients(
    db: AsyncSession,
    *,
    farmer_id: uuid.UUID,
    warehouse_id: uuid.UUID | None,
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """Resolve authorized admins and the responsible manager for a seed purchase.

    - Authorized admins: active SUPER_ADMIN users.
    - Responsible manager:
      1) If `warehouse_id` has an active assigned `Warehouse.manager_id`, target that manager.
      2) Otherwise, fall back to active MANAGER users with `seed_purchase.review`
         whose `assigned_region` matches the farmer's region.
      3) If no manager matches, escalate to Super Admins and log a warning.
    """
    excluded = set(exclude_user_ids or ())
    recipients: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()

    def _add(uid: uuid.UUID) -> None:
        if uid not in excluded and uid not in seen:
            seen.add(uid)
            recipients.append(uid)

    admin_rows = (
        await db.execute(
            select(User.id).where(
                User.role == UserRole.SUPER_ADMIN,
                User.status == UserStatus.ACTIVE,
            )
        )
    ).all()
    for (admin_id,) in admin_rows:
        _add(admin_id)

    assigned_manager_found = False
    if warehouse_id is not None:
        wh_manager_id = (
            await db.execute(
                select(Warehouse.manager_id).where(Warehouse.id == warehouse_id)
            )
        ).scalar_one_or_none()
        if wh_manager_id is not None:
            manager_user = (
                await db.execute(
                    select(User).where(
                        User.id == wh_manager_id,
                        User.status == UserStatus.ACTIVE,
                    )
                )
            ).scalar_one_or_none()
            if manager_user is not None and role_has_permission(
                manager_user.role, "seed_purchase.review"
            ):
                _add(manager_user.id)
                assigned_manager_found = True

    if not assigned_manager_found:
        managers = (
            await db.execute(
                select(User)
                .where(
                    User.role == UserRole.MANAGER,
                    User.status == UserStatus.ACTIVE,
                )
                .options(selectinload(User.staff_profile))
            )
        ).scalars().all()
        for manager in managers:
            if manager.id in excluded or not role_has_permission(
                manager.role, "seed_purchase.review"
            ):
                continue
            try:
                await region_scope.ensure_farmer_in_actor_region(
                    db, actor=manager, farmer_id=farmer_id
                )
            except ForbiddenError:
                continue
            _add(manager.id)
            assigned_manager_found = True

    if not assigned_manager_found:
        logger.warning(
            "seed_purchase_no_assigned_manager",
            farmer_id=str(farmer_id),
            warehouse_id=str(warehouse_id) if warehouse_id else None,
        )

    return recipients


async def notify_seed_purchase_reviewers(
    db: AsyncSession,
    *,
    farmer_id: uuid.UUID,
    warehouse_id: uuid.UUID | None,
    purchase_id: uuid.UUID,
    title: str = "New stock purchase",
    message: str = "A farmer submitted a stock purchase. Review required. Tap to view.",
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[Notification]:
    user_ids = await resolve_seed_purchase_recipients(
        db,
        farmer_id=farmer_id,
        warehouse_id=warehouse_id,
        exclude_user_ids=exclude_user_ids,
    )
    return await _fanout_to_user_ids(
        db,
        user_ids=user_ids,
        title=title,
        message=message,
        type_=NotificationType.INFO,
        reference_type="seed_purchase",
        reference_id=purchase_id,
        staff_alert=True,
    )


async def resolve_eligible_users_for_permission(
    db: AsyncSession,
    *,
    permission: str,
    farmer_id: uuid.UUID | None = None,
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """Resolve active users permitted to act on `permission` and scoped to `farmer_id`."""
    allowed_roles = [role for role in UserRole if role_has_permission(role, permission)]
    if not allowed_roles:
        return []

    excluded = set(exclude_user_ids or ())
    candidates = (
        await db.execute(
            select(User)
            .where(
                User.role.in_(allowed_roles),
                User.status == UserStatus.ACTIVE,
            )
            .options(selectinload(User.staff_profile))
        )
    ).scalars().all()

    eligible_ids: list[uuid.UUID] = []
    for candidate in candidates:
        if candidate.id in excluded:
            continue
        if farmer_id is not None:
            try:
                await region_scope.ensure_farmer_in_actor_region(
                    db, actor=candidate, farmer_id=farmer_id
                )
            except ForbiddenError:
                continue
        eligible_ids.append(candidate.id)
    return eligible_ids


async def notify_permission(
    db: AsyncSession,
    *,
    permission: str,
    title: str,
    message: str,
    farmer_id: uuid.UUID | None = None,
    type_: NotificationType = NotificationType.INFO,
    reference_type: str | None = None,
    reference_id: uuid.UUID | None = None,
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[Notification]:
    """Fan-out notifications only to active, scope-eligible holders of `permission`."""
    user_ids = await resolve_eligible_users_for_permission(
        db,
        permission=permission,
        farmer_id=farmer_id,
        exclude_user_ids=exclude_user_ids,
    )
    return await _fanout_to_user_ids(
        db,
        user_ids=user_ids,
        title=title,
        message=message,
        type_=type_,
        reference_type=reference_type,
        reference_id=reference_id,
    )


async def resolve_seed_purchase_recipients(
    db: AsyncSession,
    *,
    farmer_id: uuid.UUID,
    warehouse_id: uuid.UUID | None,
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """Resolve authorized admins and the responsible manager for a seed purchase.

    - Authorized admins: active SUPER_ADMIN users.
    - Responsible manager:
      1) If `warehouse_id` has an active assigned `Warehouse.manager_id`, target that manager.
      2) Otherwise, fall back to active MANAGER users with `seed_purchase.review`
         whose `assigned_region` matches the farmer's region.
      3) If no manager matches, escalate to Super Admins and log a warning.
    """
    excluded = set(exclude_user_ids or ())
    recipients: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()

    def _add(uid: uuid.UUID) -> None:
        if uid not in excluded and uid not in seen:
            seen.add(uid)
            recipients.append(uid)

    admin_rows = (
        await db.execute(
            select(User.id).where(
                User.role == UserRole.SUPER_ADMIN,
                User.status == UserStatus.ACTIVE,
            )
        )
    ).all()
    for (admin_id,) in admin_rows:
        _add(admin_id)

    assigned_manager_found = False
    if warehouse_id is not None:
        wh_manager_id = (
            await db.execute(
                select(Warehouse.manager_id).where(Warehouse.id == warehouse_id)
            )
        ).scalar_one_or_none()
        if wh_manager_id is not None:
            manager_user = (
                await db.execute(
                    select(User).where(
                        User.id == wh_manager_id,
                        User.status == UserStatus.ACTIVE,
                    )
                )
            ).scalar_one_or_none()
            if manager_user is not None and role_has_permission(
                manager_user.role, "seed_purchase.review"
            ):
                _add(manager_user.id)
                assigned_manager_found = True

    if not assigned_manager_found:
        managers = (
            await db.execute(
                select(User)
                .where(
                    User.role == UserRole.MANAGER,
                    User.status == UserStatus.ACTIVE,
                )
                .options(selectinload(User.staff_profile))
            )
        ).scalars().all()
        for manager in managers:
            if manager.id in excluded or not role_has_permission(
                manager.role, "seed_purchase.review"
            ):
                continue
            try:
                await region_scope.ensure_farmer_in_actor_region(
                    db, actor=manager, farmer_id=farmer_id
                )
            except ForbiddenError:
                continue
            _add(manager.id)
            assigned_manager_found = True

    if not assigned_manager_found:
        logger.warning(
            "seed_purchase_no_assigned_manager",
            farmer_id=str(farmer_id),
            warehouse_id=str(warehouse_id) if warehouse_id else None,
        )

    return recipients


async def notify_seed_purchase_reviewers(
    db: AsyncSession,
    *,
    farmer_id: uuid.UUID,
    warehouse_id: uuid.UUID | None,
    purchase_id: uuid.UUID,
    title: str = "New stock purchase",
    message: str = "A farmer submitted a stock purchase. Review required. Tap to view.",
    exclude_user_ids: Iterable[uuid.UUID] | None = None,
) -> list[Notification]:
    user_ids = await resolve_seed_purchase_recipients(
        db,
        farmer_id=farmer_id,
        warehouse_id=warehouse_id,
        exclude_user_ids=exclude_user_ids,
    )
    return await _fanout_to_user_ids(
        db,
        user_ids=user_ids,
        title=title,
        message=message,
        type_=NotificationType.INFO,
        reference_type="seed_purchase",
        reference_id=purchase_id,
        staff_alert=True,
    )


async def notify_super_admins(
    db: AsyncSession,
    *,
    actor: User | None = None,
    title: str,
    message: str,
    type_: NotificationType = NotificationType.INFO,
    reference_type: str | None = None,
    reference_id: uuid.UUID | None = None,
    extra_exclude_ids: Iterable[uuid.UUID] | None = None,
) -> list[Notification]:
    """Notify Super Admins of an operation performed by a farmer or manager,
    excluding the acting user so admins are not spammed by their own clicks."""
    excluded = set(extra_exclude_ids or ())
    if actor is not None:
        excluded.add(actor.id)
    return await notify_roles(
        db,
        roles=[UserRole.SUPER_ADMIN],
        title=title,
        message=message,
        type_=type_,
        reference_type=reference_type,
        reference_id=reference_id,
        exclude_user_ids=excluded,
    )
