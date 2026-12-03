from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.admin import TransactionCreateRequest, TransactionPayRequest
from app.schemas.grain import GrainProcureRequest
from app.schemas.seed import SeedDeleteRequest
from app.schemas.warehouse import WarehouseCreate, WarehouseUpdate


def test_grain_procurement_trims_text_and_enforces_decimal_contract():
    valid = GrainProcureRequest(
        farmer_id="f60f61e1-7dae-4baa-965c-93e474bddf99",
        grain_type="  Rice  ",
        grade="A",
        raw_material_kg="10.25",
        good_material_kg="9.25",
        wastage_kg="1.00",
    )
    assert valid.grain_type == "Rice"

    with pytest.raises(ValidationError):
        GrainProcureRequest(
            farmer_id="f60f61e1-7dae-4baa-965c-93e474bddf99",
            grain_type=" ",
            grade="A",
            raw_material_kg="10.255",
            good_material_kg="9.25",
            wastage_kg="1.00",
        )


def test_warehouse_update_distinguishes_omitted_from_explicit_clear():
    omitted = WarehouseUpdate()
    assert omitted.model_dump(exclude_unset=True) == {}

    explicit_clear = WarehouseUpdate(location=None)
    assert explicit_clear.model_dump(exclude_unset=True) == {"location": None}

    with pytest.raises(ValidationError):
        WarehouseUpdate(name=None)


def test_warehouse_create_trims_required_text_and_limits_capacity_precision():
    warehouse = WarehouseCreate(
        name="  North Depot ",
        address="  Main road, Adoni  ",
        total_capacity_kg=Decimal("1000.25"),
    )
    assert warehouse.name == "North Depot"
    assert warehouse.address == "Main road, Adoni"

    with pytest.raises(ValidationError):
        WarehouseCreate(
            name="D",
            address="Main road",
            total_capacity_kg=Decimal("1000.255"),
        )


def test_manual_transaction_rejects_excess_decimal_precision():
    with pytest.raises(ValidationError):
        TransactionCreateRequest(
            farmer_id="f60f61e1-7dae-4baa-965c-93e474bddf99",
            amount="12.345",
            direction="credit",
        )


def test_seed_delete_requires_a_non_blank_audit_reason():
    assert SeedDeleteRequest(reason="  Product discontinued  ").reason == (
        "Product discontinued"
    )
    with pytest.raises(ValidationError):
        SeedDeleteRequest(reason="   ")


def test_settlement_requires_reference_for_electronic_payments():
    assert TransactionPayRequest(payment_method="cash").payment_method == "cash"
    with pytest.raises(ValidationError):
        TransactionPayRequest(payment_method="upi")
    with pytest.raises(ValidationError):
        TransactionPayRequest(payment_method="upi", reference_number="UTR-123")
    payment = TransactionPayRequest(
        payment_method="upi",
        upi_id="  farmer@upi  ",
        reference_number="  UTR-123  ",
    )
    assert payment.upi_id == "farmer@upi"
    assert payment.reference_number == "UTR-123"
    rtgs_payment = TransactionPayRequest(
        payment_method="rtgs",
        reference_number="  REF-123  ",
    )
    assert rtgs_payment.reference_number == "REF-123"
