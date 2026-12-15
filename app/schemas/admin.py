import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.models.enums import (
    GrainGrade,
    NotificationType,
    TransactionDirection,
    TransactionReferenceType,
    TransactionStatus,
    UserRole,
    UserStatus,
)
from app.schemas.common import ORMBase


class TransactionPublic(ORMBase):
    id: uuid.UUID
    reference_type: TransactionReferenceType
    reference_id: uuid.UUID | None
    farmer_id: uuid.UUID
    amount: Decimal
    direction: TransactionDirection
    status: TransactionStatus
    description: str | None
    transaction_id: str | None = None
    payment_method: str | None = None
    upi_id: str | None = None
    payment_proof_url: str | None = None
    invoice_number: str | None
    created_at: datetime


class NotificationPublic(ORMBase):
    id: uuid.UUID
    title: str
    message: str
    type: NotificationType
    is_read: bool
    reference_type: str | None
    reference_id: uuid.UUID | None
    created_at: datetime


class MarketRateCreate(BaseModel):
    crop_type: str = Field(min_length=2, max_length=80)
    grade: GrainGrade
    variety: str | None = Field(default=None, max_length=100)
    price_per_kg: Decimal = Field(gt=0)
    effective_date: date


class MarketRateBulkCreate(BaseModel):
    rates: list[MarketRateCreate] = Field(min_length=1, max_length=50)


class MarketRatePublic(ORMBase):
    id: uuid.UUID
    crop_type: str
    grade: GrainGrade
    variety: str | None = None
    price_per_kg: Decimal
    change_percentage: Decimal | None = None
    effective_date: date


class MarketRateHistoryPublic(ORMBase):
    id: uuid.UUID
    crop_type: str
    grade: GrainGrade
    variety: str | None = None
    price_per_kg: Decimal
    price_per_qtl: Decimal
    effective_date: date


class ManagerCreate(BaseModel):
    """Managers/super_admins are created here, by an existing
    super_admin — never through public self-registration (mirrors the
    verified correct pattern in admin-create-user, Master Plan Module
    1/11)."""
    name: str = Field(min_length=2, max_length=255)
    phone: str = Field(min_length=8, max_length=20)
    email: str | None = None
    password: str = Field(min_length=8, max_length=128)
    role: UserRole = UserRole.MANAGER
    assigned_region: str | None = None
    department: str | None = None


class ManagerPublic(ORMBase):
    id: uuid.UUID
    name: str
    phone: str
    email: str | None
    role: UserRole
    status: UserStatus
    assigned_region: str | None = None
    department: str | None = None
    created_at: datetime


class ManagerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    phone: str | None = Field(default=None, min_length=8, max_length=20)
    email: str | None = None
    assigned_region: str | None = None
    department: str | None = None


class ManagerStatusUpdate(BaseModel):
    status: UserStatus


class ResetPasswordRequest(BaseModel):
    new_password: str = Field(min_length=8, max_length=128)


class AuditLogPublic(ORMBase):
    id: uuid.UUID
    user_id: uuid.UUID | None
    actor_name: str | None = None
    actor_role: UserRole | str | None = None
    name: str | None = None
    role: UserRole | str | None = None
    action: str
    entity_type: str | None
    entity_id: uuid.UUID | None
    old_value: dict | None = None
    new_value: dict | None = None
    details: str | None
    created_at: datetime


class AdminDashboardResponse(BaseModel):
    total_farmers: int
    active_farmers: int
    pending_farmer_approvals: int
    total_managers: int
    active_bookings: int
    pending_grain_sales: int
    total_seed_stock_kg: Decimal
    warehouse_inventory_kg: Decimal
    procurement_mtd_kg: Decimal
    revenue_mtd: Decimal
    procurement_cost_mtd: Decimal
    profit_mtd: Decimal
    pending_payments: int
    active_crops: int
    visits_today: int
    activity_7d: list[dict] = Field(default_factory=list)
    crop_distribution: list[dict] = Field(default_factory=list)


class MonthlyReportResponse(BaseModel):
    month: str
    total_seed_purchases_amount: Decimal
    total_grain_sales_amount: Decimal
    total_bookings: int
    new_farmers: int


class TransactionCreateRequest(BaseModel):
    farmer_id: uuid.UUID
    amount: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2)
    direction: TransactionDirection
    reference_type: TransactionReferenceType = TransactionReferenceType.BILLING
    description: Annotated[
        str | None,
        StringConstraints(strip_whitespace=True, max_length=1000),
    ] = None
    status: TransactionStatus = TransactionStatus.PENDING


class TransactionPayRequest(BaseModel):
    payment_method: Literal["cash", "upi", "rtgs"] = "cash"
    upi_id: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ] = None
    reference_number: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ] = None
    payment_proof_path: Annotated[
        str | None, StringConstraints(strip_whitespace=True, max_length=500)
    ] = None
    description: Annotated[
        str | None, StringConstraints(strip_whitespace=True, max_length=1000)
    ] = None

    @model_validator(mode="after")
    def _require_reference_for_electronic_payments(self):
        if self.payment_method != "cash" and not self.reference_number:
            raise ValueError("A payment reference is required for UPI or RTGS")
        if self.payment_method == "upi" and not self.upi_id:
            raise ValueError("A UPI ID or sender number is required for UPI payments")
        if self.payment_method != "upi" and self.upi_id:
            raise ValueError("UPI ID can only be provided for UPI payments")
        return self


class PublicStatsResponse(BaseModel):
    farmers: int
    crops: int
    seeds: int
    warehouses: int
