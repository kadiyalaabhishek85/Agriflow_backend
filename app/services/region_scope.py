"""Regional manager scoping helpers based on ``staff_profiles.assigned_region``."""
from __future__ import annotations

import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError
from app.models.enums import UserRole
from app.models.user import FarmerProfile, StaffProfile, User


async def get_actor_region(db: AsyncSession, actor: User | None) -> str | None:
    """Return trimmed ``assigned_region`` when *actor* is a region-scoped manager."""
    if actor is None or getattr(actor, "role", None) != UserRole.MANAGER:
        return None
    region = getattr(actor, "assigned_region", None)
    if region is None:
        region = (
            await db.execute(
                select(StaffProfile.assigned_region).where(StaffProfile.user_id == actor.id)
            )
        ).scalar_one_or_none()
    if isinstance(region, str):
        stripped = region.strip()
        return stripped or None
    return None


def farmer_region_clause(region: str):
    """Case-insensitive match against a farmer's geographic profile fields."""
    pattern = f"%{region}%"
    return or_(
        FarmerProfile.district.ilike(pattern),
        FarmerProfile.state.ilike(pattern),
        FarmerProfile.village.ilike(pattern),
        FarmerProfile.address.ilike(pattern),
        FarmerProfile.crop_address.ilike(pattern),
    )


def scoped_farmer_ids_subquery(region: str):
    return select(FarmerProfile.user_id).where(farmer_region_clause(region))


async def apply_farmer_id_region_scope(
    db: AsyncSession,
    query,
    count_query,
    *,
    actor: User | None,
    farmer_id_col,
):
    """Constrain *query* and *count_query* to farmers in the manager's assigned region."""
    region = await get_actor_region(db, actor)
    if not region:
        return query, count_query
    subq = scoped_farmer_ids_subquery(region)
    return query.where(farmer_id_col.in_(subq)), count_query.where(farmer_id_col.in_(subq))


async def ensure_farmer_in_actor_region(
    db: AsyncSession, *, actor: User | None, farmer_id: uuid.UUID
) -> None:
    """Raise ForbiddenError if a region-scoped manager targets a farmer outside their region."""
    region = await get_actor_region(db, actor)
    if not region:
        return
    match = (
        await db.execute(
            select(FarmerProfile.user_id).where(
                FarmerProfile.user_id == farmer_id,
                farmer_region_clause(region),
            )
        )
    ).scalar_one_or_none()
    if match is None:
        raise ForbiddenError("Farmer is outside your assigned region")


def apply_sort_order(sort_columns: dict, params, default_col, tie_breaker=None):
    """Resolve a whitelisted SQLAlchemy ORDER BY tuple from PageParams."""
    key = (getattr(params, "sort", None) or "").lower()
    sort_col = sort_columns.get(key, default_col)
    is_asc = (getattr(params, "order", None) or "desc").lower() == "asc"
    expr = sort_col.asc().nullslast() if is_asc else sort_col.desc().nullslast()
    if tie_breaker is not None and sort_col is not tie_breaker:
        return (expr, tie_breaker.desc())
    return (expr,)
