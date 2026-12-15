from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import cache
from app.core.config import settings
from app.core.database import get_db
from app.models.enums import GrainGrade, NotificationType, UserRole
from app.schemas.admin import MarketRateHistoryPublic, MarketRatePublic, PublicStatsResponse
from app.schemas.common import SuccessResponse
from app.schemas.seed import SeedPublic
from app.services import (
    audit_service,
    ledger_service,
    market_rate_service,
    notification_service,
    purchase_service,
)

router = APIRouter(prefix="/public", tags=["public"])


class PublicEnquiryRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=8, max_length=20)
    topic: str | None = Field(default="General Enquiry", max_length=120)
    message: str | None = Field(default=None, max_length=2000)

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, v: str) -> str:
        digits = "".join(ch for ch in v if ch.isdigit())
        if len(digits) < 10:
            raise ValueError("Phone number must contain at least 10 digits")
        return digits[-10:]


@router.get("/market-rates", response_model=SuccessResponse[list[MarketRatePublic]])
async def market_rates(db: Annotated[AsyncSession, Depends(get_db)]):
    rates = await market_rate_service.current_rates_with_change(db)
    return SuccessResponse(data=[MarketRatePublic.model_validate(r) for r in rates])


@router.get("/market-rates/history", response_model=SuccessResponse[list[MarketRateHistoryPublic]])
async def market_rate_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    crop_type: str | None = Query(None),
    grade: GrainGrade | None = Query(None),
    days: int = Query(90, ge=1, le=365),
):
    rows = await market_rate_service.list_rate_history(db, crop_type=crop_type, grade=grade, days=days)
    return SuccessResponse(data=[MarketRateHistoryPublic.model_validate(r) for r in rows])


@router.get("/seeds", response_model=SuccessResponse[list[SeedPublic]])
async def seed_catalog(db: Annotated[AsyncSession, Depends(get_db)]):
    seeds = await purchase_service.list_seeds(db, active_only=True)
    return SuccessResponse(data=[SeedPublic.model_validate(s) for s in seeds])


@router.get("/stats", response_model=SuccessResponse[PublicStatsResponse])
async def platform_stats(db: Annotated[AsyncSession, Depends(get_db)]):
    stats = await cache.get_or_set(
        cache.key(cache.PUBLIC_NAMESPACE, "stats"),
        settings.CACHE_TTL_PUBLIC_SECONDS,
        lambda: ledger_service.get_public_stats(db),
    )
    return SuccessResponse(data=PublicStatsResponse(**stats))


@router.post("/enquiries", response_model=SuccessResponse[dict], status_code=201)
async def submit_enquiry(
    body: PublicEnquiryRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    topic = (body.topic or "General Enquiry").strip()
    clean_name = body.name.strip()
    clean_msg = (body.message or "").strip()
    await audit_service.record(
        db,
        actor_id=None,
        action="public.enquiry",
        entity_type="enquiry",
        new_value={
            "name": clean_name,
            "phone": body.phone,
            "topic": topic,
            "message": clean_msg,
        },
        details=f"Public enquiry ({topic}) from {clean_name} ({body.phone})",
    )
    await notification_service.notify_roles(
        db,
        roles=[UserRole.SUPER_ADMIN],
        title="New Public Website Enquiry",
        message=f"{clean_name} ({body.phone}) submitted a {topic} enquiry.",
        type_=NotificationType.INFO,
        reference_type="enquiry",
    )
    await db.commit()
    return SuccessResponse(data={"submitted": True, "phone": body.phone})
