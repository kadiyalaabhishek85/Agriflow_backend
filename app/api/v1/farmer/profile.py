import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.farmer._mappers import paginated, profile_out
from app.core.database import get_db
from app.core.dependencies import Pagination, require_farmer
from app.core.exceptions import ConflictError, NotFoundError
from app.core.security import encrypt_aadhaar
from app.models.enums import NotificationType, UserRole
from app.models.ledger import BankChangeRequest
from app.models.user import FarmerProfile, User
from app.schemas import farmer_app as s
from app.schemas.common import PaginatedResponse, SuccessResponse
from app.services import audit_service, farmer_service, notification_service

router = APIRouter(prefix="/profile", tags=["farmer · profile"])

USER_FIELDS = {"name", "email"}


async def _load(db: AsyncSession, farmer: User) -> FarmerProfile:
    profile = (
        await db.execute(select(FarmerProfile).where(FarmerProfile.user_id == farmer.id))
    ).scalar_one_or_none()
    if profile is None:
        raise NotFoundError("Farmer profile not found")
    return profile


async def _load_latest_bank_request(db: AsyncSession, farmer_id: uuid.UUID) -> BankChangeRequest | None:
    result = await db.execute(
        select(BankChangeRequest)
        .where(BankChangeRequest.farmer_id == farmer_id)
        .order_by(BankChangeRequest.requested_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


@router.get("", response_model=SuccessResponse[s.FarmerProfileOut])
async def get_profile(
    farmer: Annotated[User, Depends(require_farmer("profile.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    profile = await _load(db, farmer)
    if not profile.farmer_code:
        await farmer_service.ensure_farmer_code(db, profile)
        await db.flush()
    latest_bank_req = await _load_latest_bank_request(db, farmer.id)
    return SuccessResponse(data=profile_out(farmer, profile, latest_bank_request=latest_bank_req))


@router.patch("", response_model=SuccessResponse[s.FarmerProfileOut])
@router.put("", response_model=SuccessResponse[s.FarmerProfileOut], include_in_schema=False)
async def update_profile(
    body: s.FarmerProfileUpdate,
    farmer: Annotated[User, Depends(require_farmer("profile.update.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    updates = body.model_dump(exclude_unset=True)
    profile = await _load(db, farmer)
    if not profile.farmer_code:
        await farmer_service.ensure_farmer_code(db, profile)

    if updates.get("email") and updates["email"] != farmer.email:
        taken = await db.execute(select(User.id).where(User.email == updates["email"], User.id != farmer.id))
        if taken.scalar_one_or_none() is not None:
            raise ConflictError("That email address is already used by another account")

    if "aadhaar_number" in updates and updates["aadhaar_number"] is not None:
        updates["aadhaar_number"] = encrypt_aadhaar(updates["aadhaar_number"])

    audit_safe: dict[str, str] = {}
    for field, value in updates.items():
        setattr(farmer if field in USER_FIELDS else profile, field, value)
        audit_safe[field] = "[REDACTED]" if field == "aadhaar_number" else str(value)
    await db.flush()
    if audit_safe:
        await notification_service.notify_roles(
            db,
            roles=[UserRole.MANAGER, UserRole.SUPER_ADMIN],
            title="Farmer profile updated",
            message=f"{farmer.name} updated their profile details.",
            type_=NotificationType.INFO,
            reference_type="user",
            reference_id=farmer.id,
        )
    await audit_service.record(
        db, actor_id=farmer.id, action="profile.update", entity_type="user", entity_id=farmer.id,
        new_value=audit_safe,
    )
    latest_bank_req = await _load_latest_bank_request(db, farmer.id)
    return SuccessResponse(data=profile_out(farmer, profile, latest_bank_request=latest_bank_req), message="Profile updated")


@router.post("/bank-request", response_model=SuccessResponse[s.BankChangeOut], status_code=201)
async def request_bank_change(
    body: s.BankChangeIn,
    farmer: Annotated[User, Depends(require_farmer("bank_change.request"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req = await farmer_service.request_bank_change(
        db,
        farmer=farmer,
        bank_name=body.bank_name,
        account_number=body.account_number,
        ifsc_code=body.ifsc_code,
        upi_id=body.upi_id,
        account_holder_name=body.account_holder_name,
        branch_name=body.branch_name,
    )
    return SuccessResponse(
        data=s.BankChangeOut(request_id=req.id, status=req.status.value),
        message="Bank change request submitted for review",
    )


@router.get("/bank-requests", response_model=PaginatedResponse[s.PendingBankRequestOut])
async def list_bank_requests(
    params: Pagination,
    farmer: Annotated[User, Depends(require_farmer("profile.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    base = select(BankChangeRequest).where(BankChangeRequest.farmer_id == farmer.id)
    if params.status and params.status.strip():
        base = base.where(func.lower(cast(BankChangeRequest.status, String)) == params.status.strip().lower())
    total = (
        await db.execute(select(func.count()).select_from(base.with_only_columns(BankChangeRequest.id).subquery()))
    ).scalar_one()
    rows = (
        await db.execute(
            base.order_by(BankChangeRequest.requested_at.desc())
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
        )
    ).scalars().all()
    items = [
        s.PendingBankRequestOut(
            request_id=r.id,
            account_holder_name=getattr(r, "account_holder_name", None),
            bank_name=r.bank_name,
            masked_account_number=s.mask_account(r.account_number),
            ifsc_code=r.ifsc_code,
            branch_name=getattr(r, "branch_name", None),
            upi_id=r.upi_id,
            status=r.status.value if hasattr(r.status, "value") else str(r.status),
            requested_at=r.requested_at,
            admin_notes=r.admin_notes,
        )
        for r in rows
    ]
    return paginated(items, total, params)
