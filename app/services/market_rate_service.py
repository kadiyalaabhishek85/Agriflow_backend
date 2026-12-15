from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ValidationError
from app.models.crop import Crop
from app.models.enums import GrainGrade
from app.models.ledger import MarketRate
from app.models.user import FarmerProfile, User
from app.services import audit_service

DEFAULT_YIELD_KG_PER_ACRE: dict[str, Decimal] = {
    "cotton": Decimal("850"),
    "paddy": Decimal("2200"),
    "rice": Decimal("2200"),
    "maize": Decimal("2400"),
    "corn": Decimal("2400"),
    "groundnut": Decimal("900"),
    "wheat": Decimal("1800"),
    "pulses": Decimal("550"),
    "soybean": Decimal("950"),
    "sugarcane": Decimal("32000"),
    "turmeric": Decimal("2500"),
    "chili": Decimal("1400"),
}
FALLBACK_YIELD_KG_PER_ACRE = Decimal("1000")


DEFAULT_CROP_TYPES: tuple[str, ...] = (
    "Rice",
    "Wheat",
    "Maize",
    "Cotton",
    "Groundnut",
    "Sugarcane",
    "Turmeric",
    "Chili",
)


async def list_available_crop_types(db: AsyncSession) -> list[str]:
    """Return deduplicated crop types from farmers' crops, profiles, rates, and defaults."""
    seen: dict[str, str] = {}

    def _add(raw: str | None) -> None:
        if not raw:
            return
        cleaned = raw.strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen:
            seen[key] = cleaned

    for default_crop in DEFAULT_CROP_TYPES:
        _add(default_crop)

    crop_rows = (
        await db.execute(select(Crop.crop_type).where(Crop.crop_type.is_not(None)).distinct())
    ).scalars().all()
    for c in crop_rows:
        _add(c)

    prof_rows = (
        await db.execute(
            select(FarmerProfile.primary_crop, FarmerProfile.secondary_crop)
        )
    ).all()
    for primary, secondary in prof_rows:
        _add(primary)
        _add(secondary)

    rate_rows = (
        await db.execute(
            select(MarketRate.crop_type).where(MarketRate.crop_type.is_not(None)).distinct()
        )
    ).scalars().all()
    for r in rate_rows:
        _add(r)

    return sorted(seen.values(), key=lambda s: s.lower())


async def list_current_rates(db: AsyncSession) -> list[MarketRate]:
    # Latest rate per (crop_type, grade) as of today.
    result = await db.execute(
        select(MarketRate).where(MarketRate.effective_date <= date.today()).order_by(MarketRate.effective_date.desc())
    )
    rows = result.scalars().all()
    latest: dict[tuple[str, str], MarketRate] = {}
    for row in rows:
        key = (row.crop_type, row.grade.value)
        if key not in latest:
            latest[key] = row
    return list(latest.values())


async def set_rate(
    db: AsyncSession,
    *,
    admin: User,
    crop_type: str,
    grade,
    price_per_kg,
    effective_date: date,
    variety: str | None = None,
) -> MarketRate:
    clean_crop = crop_type.strip()
    if not clean_crop:
        raise ValidationError("crop_type cannot be empty")
    clean_variety = variety.strip() if variety and variety.strip() else None

    dup_stmt = select(MarketRate).where(
        func.lower(MarketRate.crop_type) == clean_crop.lower(),
        MarketRate.grade == grade,
        MarketRate.effective_date == effective_date,
    )
    if clean_variety is None:
        dup_stmt = dup_stmt.where(MarketRate.variety.is_(None))
    else:
        dup_stmt = dup_stmt.where(func.lower(MarketRate.variety) == clean_variety.lower())

    existing = (await db.execute(dup_stmt.limit(1))).scalar_one_or_none()
    if existing is not None:
        old_price = str(existing.price_per_kg)
        existing.price_per_kg = price_per_kg
        existing.set_by = admin.id
        await db.flush()
        await audit_service.record(
            db, actor_id=admin.id, action="market_rate.update", entity_type="market_rate", entity_id=existing.id,
            old_value={"price_per_kg": old_price},
            new_value={
                "crop_type": clean_crop,
                "grade": grade.value,
                "variety": clean_variety,
                "price_per_kg": str(price_per_kg),
                "effective_date": str(effective_date),
            },
        )
        return existing

    rate = MarketRate(
        crop_type=clean_crop, grade=grade, variety=clean_variety, price_per_kg=price_per_kg,
        effective_date=effective_date, set_by=admin.id,
    )
    db.add(rate)
    await db.flush()
    await audit_service.record(
        db, actor_id=admin.id, action="market_rate.set", entity_type="market_rate", entity_id=rate.id,
        new_value={
            "crop_type": clean_crop,
            "grade": grade.value,
            "variety": clean_variety,
            "price_per_kg": str(price_per_kg),
            "effective_date": str(effective_date),
        },
    )
    return rate


async def set_rates_bulk(
    db: AsyncSession,
    *,
    admin: User,
    items: list[dict],
) -> list[MarketRate]:
    """Atomically create multiple market rates in a single DB transaction."""
    seen: set[tuple[str, str, str | None, date]] = set()
    created: list[MarketRate] = []
    for item in items:
        clean_crop = item["crop_type"].strip()
        clean_variety = item.get("variety").strip() if item.get("variety") and item.get("variety").strip() else None
        key = (clean_crop.lower(), item["grade"].value, clean_variety.lower() if clean_variety else None, item["effective_date"])
        if key in seen:
            raise ConflictError(
                f"Duplicate rate in bulk payload for {clean_crop} (Grade {item['grade'].value}) on {item['effective_date']}"
            )
        seen.add(key)
        created.append(
            await set_rate(
                db,
                admin=admin,
                crop_type=clean_crop,
                grade=item["grade"],
                price_per_kg=item["price_per_kg"],
                effective_date=item["effective_date"],
                variety=clean_variety,
            )
        )
    return created


async def resolve_price_per_kg(db: AsyncSession, *, crop_type: str, grade) -> Decimal:
    result = await db.execute(
        select(MarketRate.price_per_kg)
        .where(
            MarketRate.crop_type.ilike(crop_type.strip()),
            MarketRate.grade == grade,
            MarketRate.effective_date <= date.today(),
        )
        .order_by(MarketRate.effective_date.desc(), MarketRate.created_at.desc())
        .limit(1)
    )
    price = result.scalar_one_or_none()
    return Decimal(price) if price is not None else Decimal("0")


async def current_rates_with_change(db: AsyncSession) -> list[dict]:
    """Latest rate per (crop_type, grade) plus its change against the
    previous effective rate, computed from history in one windowed query
    rather than stored, so it can never drift from the real price series."""
    from sqlalchemy import func

    ranked = (
        select(
            MarketRate,
            func.row_number()
            .over(
                partition_by=(MarketRate.crop_type, MarketRate.grade),
                order_by=(MarketRate.effective_date.desc(), MarketRate.created_at.desc()),
            )
            .label("rn"),
        )
        .where(MarketRate.effective_date <= date.today())
        .subquery()
    )
    rows = (
        await db.execute(
            select(ranked).where(ranked.c.rn <= 2).order_by(ranked.c.crop_type, ranked.c.grade, ranked.c.rn)
        )
    ).mappings().all()

    out: list[dict] = []
    for row in rows:
        if row["rn"] == 1:
            out.append(
                {
                    "id": row["id"],
                    "crop_type": row["crop_type"],
                    "grade": row["grade"],
                    "variety": row["variety"],
                    "price_per_kg": Decimal(row["price_per_kg"]),
                    "effective_date": row["effective_date"],
                    "change_percentage": Decimal("0"),
                }
            )
        elif out and out[-1]["crop_type"] == row["crop_type"] and out[-1]["grade"] == row["grade"]:
            previous = Decimal(row["price_per_kg"])
            if previous:
                out[-1]["change_percentage"] = (
                    (out[-1]["price_per_kg"] - previous) / previous * 100
                ).quantize(Decimal("0.01"))
    return out


async def list_rate_history(
    db: AsyncSession,
    *,
    crop_type: str | None = None,
    grade: GrainGrade | None = None,
    days: int = 90,
) -> list[dict]:
    """Chronological market rate history rows (Tech Spec §6.1) — real DB rows only."""
    since = date.today() - timedelta(days=max(1, min(365, days)))
    stmt = select(MarketRate).where(
        MarketRate.effective_date >= since,
        MarketRate.effective_date <= date.today(),
    )
    if crop_type and crop_type.strip():
        stmt = stmt.where(MarketRate.crop_type.ilike(crop_type.strip()))
    if grade is not None:
        stmt = stmt.where(MarketRate.grade == grade)
    rows = (
        await db.execute(
            stmt.order_by(MarketRate.effective_date.asc(), MarketRate.created_at.asc())
        )
    ).scalars().all()
    return [
        {
            "id": r.id,
            "crop_type": r.crop_type,
            "grade": r.grade,
            "variety": r.variety,
            "price_per_kg": Decimal(r.price_per_kg),
            "price_per_qtl": (Decimal(r.price_per_kg) * Decimal("100")).quantize(Decimal("0.01")),
            "effective_date": r.effective_date,
        }
        for r in rows
    ]


async def estimate_yield(
    db: AsyncSession,
    *,
    crop_type: str,
    acres: Decimal,
    grade: GrainGrade = GrainGrade.A,
) -> dict:
    """Tech Spec §4.3: Expected Yield = acres * avg_kg/acre; Estimated Revenue = Expected Yield * live rate."""
    clean_crop = crop_type.strip()
    avg_yield = DEFAULT_YIELD_KG_PER_ACRE.get(clean_crop.lower(), FALLBACK_YIELD_KG_PER_ACRE)
    expected_yield_kg = (Decimal(acres) * avg_yield).quantize(Decimal("0.01"))
    live_rate = await resolve_price_per_kg(db, crop_type=clean_crop, grade=grade)
    estimated_revenue = (expected_yield_kg * live_rate).quantize(Decimal("0.01")) if live_rate > 0 else None
    return {
        "crop_type": clean_crop,
        "grade": grade,
        "acres": Decimal(acres),
        "avg_yield_kg_per_acre": avg_yield,
        "expected_yield_kg": expected_yield_kg,
        "market_rate_per_kg": live_rate if live_rate > 0 else None,
        "estimated_revenue": estimated_revenue,
    }
