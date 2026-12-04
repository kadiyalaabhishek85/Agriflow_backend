import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import Pagination, require_permission
from app.core.logging import get_logger
from app.models.user import User
from app.schemas.admin import NotificationPublic
from app.schemas.common import MessageResponse, PaginatedResponse, SuccessResponse, UnreadCountResponse
from app.schemas.common import Pagination as PaginationSchema
from app.services import notification_read_service, push_service

logger = get_logger(__name__)

router = APIRouter(prefix="/notifications", tags=["notifications"])


class DeviceTokenRegisterRequest(BaseModel):
    fcm_token: str = Field(min_length=20, max_length=4096)
    device_type: str = Field(default="android", pattern="^(android|ios|web)$")


class DeviceTokenDeleteRequest(BaseModel):
    fcm_token: str | None = Field(default=None, max_length=4096)


@router.get("", response_model=PaginatedResponse[NotificationPublic])
async def list_notifications(
    params: Pagination,
    user: Annotated[object, Depends(require_permission("notification.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    notes, total = await notification_read_service.list_for_user(db, user_id=user.id, params=params)
    total_pages = (total + params.page_size - 1) // params.page_size if total else 0
    return PaginatedResponse(
        data=[NotificationPublic.model_validate(n) for n in notes],
        pagination=PaginationSchema(page=params.page, page_size=params.page_size, total=total, total_pages=total_pages),
    )


@router.get("/unread-count", response_model=SuccessResponse[UnreadCountResponse])
async def unread_count(
    user: Annotated[object, Depends(require_permission("notification.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    count = await notification_read_service.unread_count(db, user_id=user.id)
    return SuccessResponse(data=UnreadCountResponse(unread_count=count))


@router.patch("/{notification_id}/read", response_model=MessageResponse)
async def mark_read(
    notification_id: uuid.UUID,
    user: Annotated[object, Depends(require_permission("notification.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await notification_read_service.mark_read(db, user_id=user.id, notification_id=notification_id)
    return MessageResponse(message="Marked as read")


@router.patch("/read-all", response_model=MessageResponse)
async def mark_all_read(
    user: Annotated[object, Depends(require_permission("notification.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    count = await notification_read_service.mark_all_read(db, user_id=user.id)
    return MessageResponse(message=f"Marked {count} notification(s) as read")


@router.post("/fcm-token", response_model=MessageResponse)
async def register_fcm_token(
    body: DeviceTokenRegisterRequest,
    user: Annotated[User, Depends(require_permission("device.register.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    token_preview = f"******{body.fcm_token[-6:]}" if len(body.fcm_token) > 6 else body.fcm_token
    logger.info(
        "fcm_token_registration_received",
        user_id=str(user.id),
        role=user.role.value,
        token_fingerprint=token_preview,
        device_type=body.device_type,
    )
    await push_service.register_token(
        db, user_id=user.id, fcm_token=body.fcm_token, device_type=body.device_type
    )
    return MessageResponse(message="Device registered for push notifications")


@router.delete("/fcm-token", response_model=MessageResponse)
async def unregister_fcm_token(
    user: Annotated[User, Depends(require_permission("device.register.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    fcm_token: str | None = Query(default=None, max_length=4096),
    body: DeviceTokenDeleteRequest | None = Body(default=None),
):
    token = (body.fcm_token if body and body.fcm_token else None) or fcm_token
    await push_service.unregister_token(db, user_id=user.id, fcm_token=token)
    return MessageResponse(message="Device unregistered from push notifications")


@router.post("/test-fcm", response_model=SuccessResponse[dict])
async def trigger_admin_test_fcm(
    user: Annotated[User, Depends(require_permission("notification.read.own"))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Verify Firebase credentials from .env and send a live diagnostic push to this device."""
    result = await push_service.send_test_push(
        db,
        user_id=user.id,
        channel_id="agriflow_alerts",
    )
    return SuccessResponse(data=result, message="FCM diagnostic executed")
