from decimal import Decimal

from app.core.config import settings
from app.services import sms_service


def test_alert_is_queued_only_when_stock_crosses_the_existing_threshold():
    assert sms_service.is_low_stock_transition(Decimal("500"), Decimal("499.99"))
    assert sms_service.is_low_stock_transition(Decimal("900"), Decimal("0"))
    assert not sms_service.is_low_stock_transition(Decimal("499"), Decimal("300"))
    assert not sms_service.is_low_stock_transition(Decimal("500"), Decimal("500"))
    assert not sms_service.is_low_stock_transition(Decimal("400"), Decimal("600"))


def test_msg91_alert_requires_its_own_approved_template(monkeypatch):
    monkeypatch.setattr(settings, "SMS_PROVIDER", "msg91")
    monkeypatch.setattr(settings, "MSG91_AUTH_KEY", "configured")
    monkeypatch.setattr(settings, "SMS_ALERT_TEMPLATE_ID", "")
    assert not sms_service.low_stock_alerts_available()

    monkeypatch.setattr(settings, "SMS_ALERT_TEMPLATE_ID", "approved-alert-template")
    assert sms_service.low_stock_alerts_available()
