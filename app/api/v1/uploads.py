
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import ActiveUser
from app.core.exceptions import ForbiddenError, ValidationError
from app.integrations import storage
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.common import SuccessResponse
from app.schemas.upload import DirectUploadResponse, PresignUploadRequest, PresignUploadResponse
from app.services import audit_service

router = APIRouter(prefix="/uploads", tags=["uploads"])

_FARMER_ALLOWED_BUCKETS = frozenset({"avatars", "documents", "crop_scans"})
_CHUNK_SIZE = 64 * 1024


def _authorize_upload_bucket(user: User, bucket_key: str) -> None:
    if bucket_key not in storage.BUCKET_MAP:
        raise ValidationError(f"Unknown bucket '{bucket_key}'")
    if user.role not in (UserRole.MANAGER, UserRole.SUPER_ADMIN) and bucket_key not in _FARMER_ALLOWED_BUCKETS:
        raise ForbiddenError(f"You are not authorized to upload to '{bucket_key}'")


async def _read_bounded(file: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValidationError(f"File exceeds the {settings.UPLOAD_MAX_SIZE_MB} MB limit")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/presign", response_model=SuccessResponse[PresignUploadResponse])
async def presign_upload(
    body: PresignUploadRequest,
    user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    # Replaces the base64-through-JSON anti-pattern verified in
    # agriflow-web's storageService.uploadBase64 (Master Plan Module 12):
    # the client uploads directly to storage using this signed URL, the
    # API body never carries file bytes.
    _authorize_upload_bucket(user, body.bucket)
    result = await storage.create_presigned_upload(
        bucket_key=body.bucket,
        file_name=body.file_name,
        content_type=body.content_type,
        size_bytes=body.size_bytes,
        owner_prefix=f"user_{user.id}",
    )
    await audit_service.record(
        db,
        actor_id=user.id,
        action="upload.presign",
        entity_type="storage_object",
        new_value={"bucket": body.bucket, "object_path": result["object_path"], "size_bytes": body.size_bytes},
    )
    return SuccessResponse(data=PresignUploadResponse(**result))


@router.post("", response_model=SuccessResponse[DirectUploadResponse], status_code=201)
async def upload_file(
    user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
    bucket: str = Form("documents"),
):
    _authorize_upload_bucket(user, bucket)
    max_bytes = settings.UPLOAD_MAX_SIZE_MB * 1024 * 1024
    data = await _read_bounded(file, max_bytes)
    result = await storage.upload_bytes(
        bucket_key=bucket,
        file_name=file.filename or "upload",
        content_type=file.content_type or "application/octet-stream",
        data=data,
        object_name=f"user_{user.id}/{uuid.uuid4()}",
    )
    await audit_service.record(
        db,
        actor_id=user.id,
        action="upload.direct",
        entity_type="storage_object",
        new_value={"bucket": bucket, "object_path": result["object_path"], "size_bytes": result["size_bytes"]},
    )
    return SuccessResponse(data=DirectUploadResponse(**result))
