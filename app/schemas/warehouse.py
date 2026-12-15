import uuid
from datetime import date, time
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.models.enums import BookingStatus
from app.schemas.common import ORMBase

WarehouseName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=2, max_length=160),
]
WarehouseAddress = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=4),
]
OptionalTrimmedText = Annotated[
    str | None,
    StringConstraints(strip_whitespace=True),
]


class WarehousePublic(ORMBase):
    id: uuid.UUID
    name: str
    address: str
    location: str | None = None
    contact_number: str | None = None
    total_capacity_kg: Decimal
    current_load_kg: Decimal
    manager_id: uuid.UUID | None = None
    is_active: bool


class WarehouseDeleteRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A deletion reason is required")
        return value


class WarehouseBrief(ORMBase):
    id: uuid.UUID
    name: str
    address: str | None = None
    location: str | None = None
    contact_number: str | None = None


class WarehouseSlotPublic(ORMBase):
    id: uuid.UUID
    warehouse_id: uuid.UUID
    slot_date: date
    start_time: time
    end_time: time
    capacity_kg: Decimal
    booked_kg: Decimal
    status: str

    @property
    def remaining_kg(self) -> Decimal:
        return self.capacity_kg - self.booked_kg


class BookingCreate(BaseModel):
    warehouse_id: uuid.UUID
    warehouse_slot_id: uuid.UUID
    booking_date: date
    delivery_address: str = Field(min_length=4)
    grain_type: str = Field(min_length=2, max_length=80)
    quantity_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    grain_sale_id: uuid.UUID | None = None
    notes: str | None = None


class BookingPublic(ORMBase):
    id: uuid.UUID
    farmer_id: uuid.UUID
    warehouse_id: uuid.UUID
    warehouse_slot_id: uuid.UUID | None
    grain_sale_id: uuid.UUID | None
    booking_date: date
    slot_time: str | None = None
    grain_type: str
    quantity_kg: Decimal
    status: BookingStatus
    notes: str | None


class BookingStatusUpdate(BaseModel):
    status: BookingStatus
    notes: str | None = None


class WarehouseCreate(BaseModel):
    name: WarehouseName
    address: WarehouseAddress
    location: OptionalTrimmedText = None
    contact_number: OptionalTrimmedText = None
    total_capacity_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    manager_id: uuid.UUID | None = None


class WarehouseUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: WarehouseName | None = None
    address: WarehouseAddress | None = None
    location: OptionalTrimmedText = None
    contact_number: OptionalTrimmedText = None
    total_capacity_kg: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=14,
        decimal_places=2,
    )
    manager_id: uuid.UUID | None = None
    is_active: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_null_for_non_nullable_fields(cls, values):
        if isinstance(values, dict):
            for field in ("name", "address", "total_capacity_kg", "is_active"):
                if field in values and values[field] is None:
                    raise ValueError(f"{field} cannot be cleared")
        return values


class WarehouseInventoryAdd(BaseModel):
    grain_type: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=2, max_length=80),
    ]
    quantity_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=2)


class WarehouseInventoryPublic(ORMBase):
    id: uuid.UUID
    warehouse_id: uuid.UUID
    grain_type: str
    quantity_kg: Decimal


class WarehouseSlotCreate(BaseModel):
    warehouse_id: uuid.UUID
    slot_date: date
    start_time: time
    end_time: time
    capacity_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=2)


class WarehouseSlotUpdate(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|cancelled)$")
    capacity_kg: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=14,
        decimal_places=2,
    )
