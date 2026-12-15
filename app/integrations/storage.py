"""
File upload — presigned URL flow (Master Plan Module 12).

Replaces the verified anti-pattern in agriflow-web's
storageService.uploadBase64 (client converts file -> base64 -> JSON body
-> Edge Function decodes -> re-uploads). The client now uploads directly
to storage using a short-lived signed URL; the API body never carries
file bytes.

STORAGE_PROVIDER stays "supabase" initially per Master Plan §2's
deliberate scope decision (don't change the database AND the storage
backend AND the API layer at once). This module is intentionally a thin
adapter so swapping to S3-compatible storage later is a contained change.
"""
import asyncio
import uuid
from functools import lru_cache

import httpx

from app.core.config import settings
from app.core.exceptions import ValidationError

ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
BUCKET_MAP = {
    "documents": settings.STORAGE_BUCKET_DOCUMENTS,
    "visits": settings.STORAGE_BUCKET_VISITS,
    "seeds": settings.STORAGE_BUCKET_SEEDS,
    "avatars": settings.STORAGE_BUCKET_AVATARS,
    "crop_scans": settings.STORAGE_BUCKET_CROP_SCANS,
}


@lru_cache
def _s3_client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        region_name=settings.S3_REGION,
        endpoint_url=settings.S3_ENDPOINT_URL or None,
        aws_access_key_id=settings.S3_ACCESS_KEY_ID,
        aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _require_s3() -> bool:
    return bool(settings.S3_BUCKET and settings.S3_ACCESS_KEY_ID and settings.S3_SECRET_ACCESS_KEY)


def _is_private_key(key: str) -> bool:
    normalized = key.lstrip("/")
    private_buckets = {
        settings.STORAGE_BUCKET_DOCUMENTS,
        settings.STORAGE_BUCKET_VISITS,
        settings.STORAGE_BUCKET_CROP_SCANS,
        "documents",
        "visits",
        "crop_scans",
        "farmer-documents",
        "farm-visits",
        "crop-scans",
    }
    bucket_prefix = normalized.split("/", 1)[0]
    return bucket_prefix in private_buckets


def _s3_read_url(key: str) -> str:
    if settings.S3_PUBLIC_BASE_URL and not _is_private_key(key):
        base = settings.S3_PUBLIC_BASE_URL.rstrip("/")
        # Supabase public object URLs require `/<bucket>/<object_key>`.
        # When S3_PUBLIC_BASE_URL points at `.../storage/v1/object/public`
        # without the bucket suffix, include settings.S3_BUCKET.
        if (
            base.endswith("/storage/v1/object/public")
            and settings.S3_BUCKET
            and not key.startswith(f"{settings.S3_BUCKET}/")
        ):
            return f"{base}/{settings.S3_BUCKET}/{key}"
        return f"{base}/{key}"
    if not _require_s3():
        if not settings.SUPABASE_URL:
            raise ValidationError("Storage provider is not configured for reading files")
        return f"{settings.SUPABASE_URL}/storage/v1/object/public/{key}"
    return _s3_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.S3_BUCKET, "Key": key},
        ExpiresIn=settings.S3_PRESIGN_EXPIRES_SECONDS,
    )


def is_local_device_path(value: str | None) -> bool:
    """Returns True if *value* looks like a local mobile/desktop filesystem path."""
    if not value:
        return False
    v = value.strip()
    if not v:
        return False
    lower = v.lower()
    if lower.startswith(("file://", "content://", "/data/", "/storage/emulated/", "/var/mobile/")):
        return True
    if len(v) >= 3 and v[1:3] in (":\\", ":/"):
        return True
    return False


def resolve_media_url(raw_url: str | None) -> str | None:
    """Normalizes stored image/document references into a valid, non-expired URL."""
    if not raw_url:
        return None
    trimmed = raw_url.strip()
    if not trimmed or is_local_device_path(trimmed):
        return None

    # Repair legacy Supabase public URLs that omitted S3_BUCKET (`.../public/uploads/...`)
    marker = "/storage/v1/object/public/"
    if marker in trimmed and settings.STORAGE_PROVIDER == "s3" and settings.S3_BUCKET:
        tail = trimmed.split(marker, 1)[1].split("?", 1)[0].lstrip("/")
        if tail and not tail.startswith(f"{settings.S3_BUCKET}/"):
            return read_url(tail)

    # Refresh S3 presigned URLs (e.g. farm-visits / farmer-documents / crop-scans)
    if "X-Amz-Date=" in trimmed and "X-Amz-Expires=" in trimmed:
        path_part = trimmed.split("?", 1)[0]
        if settings.S3_BUCKET and f"/{settings.S3_BUCKET}/" in path_part:
            key = path_part.split(f"/{settings.S3_BUCKET}/", 1)[1].lstrip("/")
            if key:
                return read_url(key)
        for prefix in ("uploads/", "farm-visits/", "farmer-documents/", "crop-scans/", "avatars/"):
            if f"/{prefix}" in path_part:
                key = prefix + path_part.split(f"/{prefix}", 1)[1].lstrip("/")
                return read_url(key)

    if trimmed.startswith(("http://", "https://", "data:")):
        return trimmed
    return read_url(trimmed)


def resolve_seed_image_url(raw_url: str | None) -> str | None:
    return resolve_media_url(raw_url)


def read_url(object_path: str | None) -> str | None:
    """Turns a stored object path into a URL the client can fetch."""
    if not object_path:
        return None
    if object_path.startswith(("http://", "https://")):
        return object_path
    if settings.STORAGE_PROVIDER == "s3" and _require_s3():
        return _s3_read_url(object_path)
    if settings.SUPABASE_URL:
        return f"{settings.SUPABASE_URL}/storage/v1/object/public/{object_path}"
    return object_path


def presigned_download_url(object_path: str) -> str:
    if settings.STORAGE_PROVIDER == "s3" and _require_s3():
        return _s3_read_url(object_path)
    return read_url(object_path) or object_path


def _safe_extension(file_name: str) -> str:
    if not file_name or "/" in file_name or "\\" in file_name or ".." in file_name or "\x00" in file_name:
        raise ValidationError("Invalid file name")
    if "." not in file_name:
        raise ValidationError("File must have an extension")
    ext = file_name.rsplit(".", 1)[-1].lower()
    if ext not in {"jpg", "jpeg", "png", "webp", "pdf"}:
        raise ValidationError(f"File extension .{ext} is not allowed")
    return ext


def _validate_magic_bytes(content_type: str, data: bytes) -> None:
    if content_type == "image/jpeg" and not data.startswith(b"\xff\xd8"):
        raise ValidationError("File contents do not match image/jpeg")
    if content_type == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValidationError("File contents do not match image/png")
    if content_type == "image/webp" and not (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        raise ValidationError("File contents do not match image/webp")
    if content_type == "application/pdf" and not data.startswith(b"%PDF-"):
        raise ValidationError("File contents do not match application/pdf")


async def create_presigned_upload(
    *,
    bucket_key: str,
    file_name: str,
    content_type: str,
    size_bytes: int,
    owner_prefix: str | None = None,
) -> dict:
    if bucket_key not in BUCKET_MAP:
        raise ValidationError(f"Unknown bucket '{bucket_key}'")
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise ValidationError(f"Content type '{content_type}' is not allowed")
    max_bytes = settings.UPLOAD_MAX_SIZE_MB * 1024 * 1024
    if size_bytes > max_bytes:
        raise ValidationError(f"File exceeds the {settings.UPLOAD_MAX_SIZE_MB} MB limit")

    ext = _safe_extension(file_name)
    bucket = BUCKET_MAP[bucket_key]
    prefix = f"{owner_prefix.strip('/')}/" if owner_prefix and owner_prefix.strip("/") else ""
    object_name = f"{prefix}{uuid.uuid4()}.{ext}"
    object_path = f"{bucket}/{object_name}"

    if settings.STORAGE_PROVIDER == "s3":
        if not _require_s3():
            raise ValidationError("S3 storage is not configured")
        upload_url = _s3_client().generate_presigned_url(
            "put_object",
            Params={"Bucket": settings.S3_BUCKET, "Key": object_path, "ContentType": content_type},
            ExpiresIn=settings.S3_PRESIGN_EXPIRES_SECONDS,
        )
        return {
            "upload_url": upload_url,
            "object_path": object_path,
            "expires_in": settings.S3_PRESIGN_EXPIRES_SECONDS,
            "method": "PUT",
        }

    # Supabase provider
    if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY):
        raise ValidationError("Supabase storage is not configured")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{settings.SUPABASE_URL}/storage/v1/object/upload/sign/{bucket}/{object_name}",
            headers={"Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        return {
            "upload_url": f"{settings.SUPABASE_URL}/storage/v1{payload['url']}",
            "object_path": object_path,
            "expires_in": 120,
            "method": "PUT",
        }


async def upload_bytes(
    *,
    bucket_key: str,
    file_name: str,
    content_type: str,
    data: bytes,
    object_name: str | None = None,
    max_size_mb: int | None = None,
    allowed_content_types: set[str] | None = None,
) -> dict:
    """Server-side multipart upload, for clients that cannot use the
    presigned flow (the existing web form posts multipart/form-data, and
    mobile clients on flaky connections prefer a single request)."""
    if bucket_key not in BUCKET_MAP:
        raise ValidationError(f"Unknown bucket '{bucket_key}'")
    if content_type not in (allowed_content_types or ALLOWED_CONTENT_TYPES):
        raise ValidationError(f"Content type '{content_type}' is not allowed")
    limit_mb = max_size_mb or settings.UPLOAD_MAX_SIZE_MB
    if len(data) > limit_mb * 1024 * 1024:
        raise ValidationError(f"File exceeds the {limit_mb} MB limit")
    if not data:
        raise ValidationError("File is empty")
    _validate_magic_bytes(content_type, data)

    ext = _safe_extension(file_name)
    bucket = BUCKET_MAP[bucket_key]
    actual_object_name = f"{object_name}.{ext}" if object_name else f"{uuid.uuid4()}.{ext}"
    object_path = f"{bucket}/{actual_object_name}"

    if settings.STORAGE_PROVIDER == "s3":
        if not _require_s3():
            raise ValidationError("S3 storage is not configured")
        await asyncio.to_thread(
            _s3_client().put_object,
            Bucket=settings.S3_BUCKET,
            Key=object_path,
            Body=data,
            ContentType=content_type,
        )
        return {
            "object_path": object_path,
            "public_url": _s3_read_url(object_path),
            "size_bytes": len(data),
            "content_type": content_type,
        }

    # Supabase provider — fail closed when unconfigured or upstream fails
    if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY):
        raise ValidationError("Supabase storage is not configured")

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/storage/v1/object/{bucket}/{actual_object_name}",
                headers={
                    "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
                    "Content-Type": content_type,
                },
                content=data,
                timeout=30.0,
            )
    except httpx.HTTPError as exc:
        raise ValidationError(f"Storage upload failed: {exc}") from exc

    if resp.status_code not in (200, 201):
        raise ValidationError(f"Storage upload failed (HTTP {resp.status_code})")

    return {
        "object_path": object_path,
        "public_url": read_url(object_path) or object_path,
        "size_bytes": len(data),
        "content_type": content_type,
    }
