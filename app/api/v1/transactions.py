import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import Pagination, require_permission
from app.core.exceptions import ValidationError
from app.integrations import storage
from app.schemas.admin import (
    TransactionCreateRequest,
    TransactionPayRequest,
    TransactionPublic,
)
from app.schemas.common import PaginatedResponse, SuccessResponse
from app.schemas.common import Pagination as PaginationSchema
from app.services import ledger_service

router = APIRouter(prefix="/transactions", tags=["transactions"])


def _transaction_public(txn) -> TransactionPublic:
    response = TransactionPublic.model_validate(txn)
    if txn.payment_proof_path:
        response.payment_proof_url = storage.resolve_media_url(txn.payment_proof_path)
    return response


@router.get("", response_model=PaginatedResponse[TransactionPublic])
async def list_transactions(
    params: Pagination,
    actor: Annotated[object, Depends(require_permission("transaction.read"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    reference_type: str | None = Query(default=None),
    direction: str | None = Query(default=None),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
):
    # Manual transactions are created by POST /transactions; linked
    # transactions may also be created as a side effect of business workflows.
    txns, total = await ledger_service.list_transactions_for_actor(
        db,
        actor=actor,
        params=params,
        reference_type=reference_type,
        direction=direction,
        from_date=from_date,
        to_date=to_date,
    )
    total_pages = (total + params.page_size - 1) // params.page_size if total else 0
    return PaginatedResponse(
        data=[_transaction_public(t) for t in txns],
        pagination=PaginationSchema(page=params.page, page_size=params.page_size, total=total, total_pages=total_pages),
    )


@router.post("", response_model=SuccessResponse[TransactionPublic], status_code=201)
async def create_transaction(
    body: TransactionCreateRequest,
    actor: Annotated[object, Depends(require_permission("transaction.create"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    txn = await ledger_service.create_manual_transaction(
        db,
        actor=actor,
        farmer_id=body.farmer_id,
        amount=body.amount,
        direction=body.direction,
        reference_type=body.reference_type,
        description=body.description,
        status=body.status,
    )
    return SuccessResponse(data=_transaction_public(txn))


@router.patch("/{transaction_id}/pay", response_model=SuccessResponse[TransactionPublic])
async def pay_transaction(
    transaction_id: uuid.UUID,
    body: TransactionPayRequest,
    actor: Annotated[object, Depends(require_permission("transaction.pay"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if body.payment_proof_path and not body.payment_proof_path.startswith(
        f"{storage.BUCKET_MAP['documents']}/"
    ):
        raise ValidationError("Payment proof must be uploaded to the documents bucket")
    txn = await ledger_service.mark_transaction_paid(
        db,
        actor=actor,
        transaction_id=transaction_id,
        description=body.description,
        payment_method=body.payment_method,
        upi_id=body.upi_id,
        reference_number=body.reference_number,
        payment_proof_path=body.payment_proof_path,
    )
    return SuccessResponse(data=_transaction_public(txn))
