import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import Pagination, require_permission
from app.models.enums import DocumentType
from app.schemas.common import PaginatedResponse, SuccessResponse
from app.schemas.common import Pagination as PaginationSchema
from app.schemas.farmer import (
    BankChangeRequestCreate,
    BankChangeRequestPublic,
    BankChangeReviewRequest,
    FarmerAdminUpdateRequest,
    FarmerAdminView,
    FarmerApprovalRequest,
    FarmerBankDetailsReveal,
    FarmerCreateRequest,
    FarmerDashboardResponse,
    FarmerDocumentView,
    FarmerProfilePublic,
    ProfileChangeRequestPublic,
    ProfileChangeReviewRequest,
    UpdateFarmerProfileRequest,
)
from app.services import document_service, farmer_service

router = APIRouter(prefix="/farmers", tags=["farmers"])


@router.get("/me", response_model=SuccessResponse[FarmerProfilePublic])
async def get_my_profile(
    user: Annotated[object, Depends(require_permission("profile.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    _, profile = await farmer_service.get_own_profile(db, user=user)
    return SuccessResponse(data=FarmerProfilePublic.model_validate(profile))


@router.patch("/me", response_model=SuccessResponse[FarmerProfilePublic])
async def update_my_profile(
    body: UpdateFarmerProfileRequest,
    user: Annotated[object, Depends(require_permission("profile.update.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req, profile = await farmer_service.submit_profile_change_request(
        db, farmer=user, updates=body.model_dump(exclude_unset=True)
    )
    msg = (
        "Your changes were submitted for approval."
        if req is not None
        else "No changes detected."
    )
    return SuccessResponse(data=FarmerProfilePublic.model_validate(profile), message=msg)


@router.get("/me/dashboard", response_model=SuccessResponse[FarmerDashboardResponse])
async def get_my_dashboard(
    farmer: Annotated[object, Depends(require_permission("dashboard.farmer.read"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    data = await farmer_service.get_farmer_dashboard(db, farmer=farmer)
    return SuccessResponse(data=FarmerDashboardResponse.model_validate(data))


@router.post("/me/bank-change-requests", response_model=SuccessResponse[BankChangeRequestPublic], status_code=201)
async def request_bank_change(
    body: BankChangeRequestCreate,
    user: Annotated[object, Depends(require_permission("bank_change.request"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req = await farmer_service.request_bank_change(
        db, farmer=user, bank_name=body.bank_name, account_number=body.account_number,
        ifsc_code=body.ifsc_code, upi_id=body.upi_id,
    )
    return SuccessResponse(data=BankChangeRequestPublic.model_validate(req))


@router.get("/bank-change-requests", response_model=PaginatedResponse[BankChangeRequestPublic])
async def list_bank_change_requests(
    params: Pagination,
    _: Annotated[object, Depends(require_permission("bank_change.review"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rows, total = await farmer_service.list_bank_change_requests(db, params=params)
    total_pages = (total + params.page_size - 1) // params.page_size if total else 0
    return PaginatedResponse(
        data=[BankChangeRequestPublic.model_validate(r) for r in rows],
        pagination=PaginationSchema(page=params.page, page_size=params.page_size, total=total, total_pages=total_pages),
    )


@router.get("/bank-change-requests/{request_id}", response_model=SuccessResponse[BankChangeRequestPublic])
async def get_bank_change_request(
    request_id: uuid.UUID,
    _: Annotated[object, Depends(require_permission("bank_change.review"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req = await farmer_service.get_bank_change_request(db, request_id=request_id)
    return SuccessResponse(data=BankChangeRequestPublic.model_validate(req))


@router.patch("/bank-change-requests/{request_id}", response_model=SuccessResponse[BankChangeRequestPublic])
async def review_bank_change(
    request_id: uuid.UUID,
    body: BankChangeReviewRequest,
    reviewer: Annotated[object, Depends(require_permission("bank_change.review"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req = await farmer_service.review_bank_change(
        db, reviewer=reviewer, request_id=request_id, approve=body.approve, admin_notes=body.admin_notes
    )
    return SuccessResponse(data=BankChangeRequestPublic.model_validate(req))


@router.get("/profile-change-requests", response_model=PaginatedResponse[ProfileChangeRequestPublic])
async def list_profile_change_requests(
    params: Pagination,
    _: Annotated[object, Depends(require_permission("farmer.approve"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    rows, total = await farmer_service.list_profile_change_requests(
        db, params=params, status_filter=params.status
    )
    total_pages = (total + params.page_size - 1) // params.page_size if total else 0
    return PaginatedResponse(
        data=[farmer_service.build_profile_change_public(req, farmer=farmer) for req, farmer in rows],
        pagination=PaginationSchema(page=params.page, page_size=params.page_size, total=total, total_pages=total_pages),
    )


@router.patch("/profile-change-requests/{request_id}", response_model=SuccessResponse[ProfileChangeRequestPublic])
async def review_profile_change_request(
    request_id: uuid.UUID,
    body: ProfileChangeReviewRequest,
    reviewer: Annotated[object, Depends(require_permission("farmer.approve"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    req, farmer = await farmer_service.review_profile_change(
        db, reviewer=reviewer, request_id=request_id, approve=body.approve, admin_notes=body.admin_notes
    )
    return SuccessResponse(data=farmer_service.build_profile_change_public(req, farmer=farmer))


@router.get("", response_model=PaginatedResponse[FarmerAdminView])
async def list_farmers(
    params: Pagination,
    actor: Annotated[object, Depends(require_permission("farmer.read"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    farmers, total = await farmer_service.list_farmers(db, params=params, actor=actor)
    pending_map = await farmer_service.get_pending_profile_requests_map(
        db, farmer_ids=[f.id for f in farmers]
    )
    total_pages = (total + params.page_size - 1) // params.page_size if total else 0
    items = []
    for f in farmers:
        view = FarmerAdminView.model_validate(f)
        if f.id in pending_map:
            view.pending_profile_request = farmer_service.build_profile_change_public(
                pending_map[f.id], farmer=f
            )
        items.append(view)
    return PaginatedResponse(
        data=items,
        pagination=PaginationSchema(page=params.page, page_size=params.page_size, total=total, total_pages=total_pages),
    )


@router.patch("/{farmer_id}/approval", response_model=SuccessResponse[FarmerAdminView])
async def set_farmer_approval(
    farmer_id: uuid.UUID,
    body: FarmerApprovalRequest,
    reviewer: Annotated[object, Depends(require_permission("farmer.approve"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    farmer = await farmer_service.set_approval(db, reviewer=reviewer, farmer_id=farmer_id, new_status=body.status)
    return SuccessResponse(data=FarmerAdminView.model_validate(farmer))


@router.post("", response_model=SuccessResponse[FarmerAdminView], status_code=201)
async def create_farmer(
    body: FarmerCreateRequest,
    creator: Annotated[object, Depends(require_permission("farmer.create"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    farmer = await farmer_service.create_farmer(
        db, creator=creator, name=body.name, phone=body.phone, email=body.email,
        password=body.password, address=body.address, acres_of_land=body.acres_of_land,
        crop_address=body.crop_address,
    )
    return SuccessResponse(data=FarmerAdminView.model_validate(farmer))


@router.get("/{farmer_id}", response_model=SuccessResponse[FarmerAdminView])
async def get_farmer(
    farmer_id: uuid.UUID,
    actor: Annotated[object, Depends(require_permission("farmer.read"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    farmer, _profile = await farmer_service.get_farmer_detail(db, farmer_id=farmer_id, actor=actor)
    pending_map = await farmer_service.get_pending_profile_requests_map(db, farmer_ids=[farmer.id])
    view = FarmerAdminView.model_validate(farmer)
    if farmer.id in pending_map:
        view.pending_profile_request = farmer_service.build_profile_change_public(
            pending_map[farmer.id], farmer=farmer
        )
    return SuccessResponse(data=view)


@router.get("/{farmer_id}/documents", response_model=SuccessResponse[list[FarmerDocumentView]])
async def list_farmer_documents(
    farmer_id: uuid.UUID,
    actor: Annotated[object, Depends(require_permission("farmer.read"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await farmer_service.get_farmer_detail(db, farmer_id=farmer_id, actor=actor)
    docs = await document_service.list_farmer_documents(db, farmer_id=farmer_id)
    return SuccessResponse(data=[FarmerDocumentView.model_validate(d) for d in docs])


@router.post("/{farmer_id}/documents", response_model=SuccessResponse[FarmerDocumentView], status_code=201)
async def upload_farmer_document(
    farmer_id: uuid.UUID,
    actor: Annotated[object, Depends(require_permission("farmer.create"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
    doc_type: DocumentType = Form(...),
):
    farmer, _ = await farmer_service.get_farmer_detail(db, farmer_id=farmer_id, actor=actor)
    doc, url = await document_service.upload_document(
        db,
        farmer=farmer,
        actor=actor,
        doc_type=doc_type,
        file_name=file.filename or "document",
        content_type=file.content_type or "application/octet-stream",
        data=await file.read(),
    )
    return SuccessResponse(
        data=FarmerDocumentView(
            id=doc.id,
            farmer_id=doc.farmer_id,
            document_type=doc.document_type,
            object_path=doc.object_path,
            url=url,
            content_type=doc.content_type,
            size_bytes=doc.size_bytes,
            created_at=doc.created_at,
        ),
        message="Document uploaded",
    )


@router.get("/{farmer_id}/bank-details", response_model=SuccessResponse[FarmerBankDetailsReveal])
async def reveal_farmer_bank_details(
    farmer_id: uuid.UUID,
    actor: Annotated[object, Depends(require_permission("bank_change.review"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    data = await farmer_service.get_decrypted_bank_details(db, actor=actor, farmer_id=farmer_id)
    return SuccessResponse(data=FarmerBankDetailsReveal(**data))


@router.patch("/{farmer_id}", response_model=SuccessResponse[FarmerAdminView])
async def update_farmer(
    farmer_id: uuid.UUID,
    body: FarmerAdminUpdateRequest,
    actor: Annotated[object, Depends(require_permission("farmer.create"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    farmer = await farmer_service.update_farmer_by_admin(
        db, actor=actor, farmer_id=farmer_id, **body.model_dump(exclude_unset=True)
    )
    return SuccessResponse(data=FarmerAdminView.model_validate(farmer))
