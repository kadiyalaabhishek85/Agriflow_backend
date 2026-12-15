import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.integrations.storage import is_local_device_path

from app.models.enums import CropStatus, VisitStatus
from app.schemas.common import ORMBase


class CropCreate(BaseModel):
    crop_type: str = Field(min_length=2, max_length=80)
    acres: Decimal = Field(gt=0)
    sowing_date: date


class CropPublic(ORMBase):
    id: uuid.UUID
    farmer_id: uuid.UUID
    crop_type: str
    acres: Decimal
    sowing_date: date
    harvest_date: date | None
    status: CropStatus
    current_month: int
    created_at: datetime


class FarmVisitPublic(ORMBase):
    id: uuid.UUID
    crop_id: uuid.UUID
    farmer_id: uuid.UUID
    staff_id: uuid.UUID | None
    visit_month: int
    scheduled_date: date | None
    actual_date: date | None
    status: VisitStatus
    verified_acres: Decimal | None
    report: str | None
    notes: str | None = None
    image_path: str | None = None
    image_url: str | None = None
    diagnosis: str | None = None
    recommendation: str | None = None
    created_at: datetime | None = None


class VisitScheduleUpdate(BaseModel):
    staff_id: uuid.UUID | None = None
    scheduled_date: date | None = None

    @field_validator("scheduled_date")
    @classmethod
    def _scheduled_date_not_in_past(cls, value: date | None) -> date | None:
        if value is not None and value < date.today():
            raise ValueError("scheduled_date cannot be in the past")
        return value


class VisitCompleteRequest(BaseModel):
    verified_acres: Decimal = Field(gt=0)
    report: str = Field(min_length=1)
    diagnosis: str | None = None
    recommendation: str | None = None
    image_path: str | None = None
    actual_date: date | None = None

    @field_validator("image_path")
    @classmethod
    def _reject_local_device_path(cls, value: str | None) -> str | None:
        if is_local_device_path(value):
            raise ValueError("Local device file paths cannot be saved as visit photo paths")
        return value


class FarmVisitCreate(BaseModel):
    crop_id: uuid.UUID
    visit_month: int = Field(ge=1, le=6)
    scheduled_date: date
    staff_id: uuid.UUID | None = None

    @field_validator("scheduled_date")
    @classmethod
    def _scheduled_date_not_in_past(cls, value: date) -> date:
        if value < date.today():
            raise ValueError("scheduled_date cannot be in the past")
        return value
