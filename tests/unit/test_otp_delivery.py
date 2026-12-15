"""Unit tests for SMS OTP delivery adapters and fail-closed production guards."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import Settings, settings
from app.core.exceptions import ValidationError
from app.services import otp_service


@pytest.mark.asyncio
async def test_production_without_sms_provider_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "SMS_PROVIDER", "")

    with pytest.raises(ValidationError, match="No SMS provider"):
        await otp_service.deliver(phone="9876543210", code="123456", purpose="registration")


@pytest.mark.asyncio
async def test_msg91_sms_delivery_dispatches_flow_payload(monkeypatch):
    monkeypatch.setattr(settings, "SMS_PROVIDER", "msg91")
    monkeypatch.setattr(settings, "MSG91_AUTH_KEY", "msg91-key")
    monkeypatch.setattr(settings, "MSG91_TEMPLATE_ID", "tmpl-123")
    monkeypatch.setattr(settings, "MSG91_SENDER_ID", "AGFLOW")

    resp = MagicMock(status_code=200)
    mock_post = AsyncMock(return_value=resp)

    with patch("httpx.AsyncClient.post", new=mock_post):
        await otp_service.deliver(phone="9876543210", code="654321", purpose="registration")

    mock_post.assert_awaited_once()
    args, kwargs = mock_post.call_args
    assert "msg91.com/api/v5/flow" in args[0]
    assert kwargs["headers"]["authkey"] == "msg91-key"
    assert kwargs["json"]["recipients"][0]["mobiles"] == "919876543210"
    assert kwargs["json"]["recipients"][0]["otp"] == "654321"


@pytest.mark.asyncio
async def test_twilio_sms_delivery_dispatches_form_payload(monkeypatch):
    monkeypatch.setattr(settings, "SMS_PROVIDER", "twilio")
    monkeypatch.setattr(settings, "TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "tok456")
    monkeypatch.setattr(settings, "TWILIO_FROM_NUMBER", "+15005550006")

    resp = MagicMock(status_code=201)
    mock_post = AsyncMock(return_value=resp)

    with patch("httpx.AsyncClient.post", new=mock_post):
        await otp_service.deliver(phone="9876543210", code="112233", purpose="password_reset")

    mock_post.assert_awaited_once()
    args, kwargs = mock_post.call_args
    assert "Accounts/AC123/Messages.json" in args[0]
    assert kwargs["auth"] == ("AC123", "tok456")
    assert kwargs["data"]["To"] == "+919876543210"
    assert "112233" in kwargs["data"]["Body"]


@pytest.mark.asyncio
async def test_webhook_sms_delivery_raises_on_http_error(monkeypatch):
    monkeypatch.setattr(settings, "SMS_PROVIDER", "webhook")
    monkeypatch.setattr(settings, "SMS_WEBHOOK_URL", "https://sms.example.com/send")
    monkeypatch.setattr(settings, "SMS_WEBHOOK_SECRET", "sec")

    resp = MagicMock(status_code=503)
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp)):
        with pytest.raises(ValidationError, match="HTTP 503"):
            await otp_service.deliver(phone="9876543210", code="999888", purpose="registration")


def test_config_flags_incomplete_sms_provider_settings():
    s = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@db.example.com:5432/x",
        JWT_SECRET_KEY="a" * 40,
        CORS_ALLOWED_ORIGINS="https://app.example.com",
        REDIS_URL="redis://cache.internal:6379/0",
        SUPABASE_URL="https://x.supabase.co",
        SUPABASE_SERVICE_ROLE_KEY="key",
        SMS_PROVIDER="twilio",
    )
    problems = s.validate_for_production()
    assert any("SMS_PROVIDER=twilio" in p for p in problems)
