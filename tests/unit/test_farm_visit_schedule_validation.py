from datetime import date, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.crop import FarmVisitCreate, VisitScheduleUpdate


def test_farm_visit_create_accepts_today_and_future_dates():
    today = date.today()
    payload = {
        "crop_id": str(uuid4()),
        "visit_month": 1,
        "scheduled_date": today,
    }

    assert FarmVisitCreate(**payload).scheduled_date == today
    assert (
        FarmVisitCreate(
            **{**payload, "scheduled_date": today + timedelta(days=1)}
        ).scheduled_date
        == today + timedelta(days=1)
    )


def test_farm_visit_create_rejects_past_dates():
    with pytest.raises(ValidationError, match="scheduled_date cannot be in the past"):
        FarmVisitCreate(
            crop_id=uuid4(),
            visit_month=1,
            scheduled_date=date.today() - timedelta(days=1),
        )


def test_visit_reschedule_accepts_today_and_future_dates():
    today = date.today()

    assert VisitScheduleUpdate(scheduled_date=today).scheduled_date == today
    assert (
        VisitScheduleUpdate(scheduled_date=today + timedelta(days=1)).scheduled_date
        == today + timedelta(days=1)
    )


def test_visit_reschedule_rejects_past_dates():
    with pytest.raises(ValidationError, match="scheduled_date cannot be in the past"):
        VisitScheduleUpdate(scheduled_date=date.today() - timedelta(days=1))


def test_visit_assignment_without_date_remains_valid():
    assert VisitScheduleUpdate(staff_id=uuid4()).scheduled_date is None
