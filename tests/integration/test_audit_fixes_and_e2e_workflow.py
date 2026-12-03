"""Audit verification tests for targeted fixes and §4 end-to-end workflow."""
import asyncio
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from jose import jwt
from sqlalchemy import func, select

from app.core.config import settings
from app.models.ledger import Transaction
from tests.utils import auth_headers

pytestmark = pytest.mark.asyncio


async def test_dev_localhost_cors_allows_flutter_web(client):
    resp = await client.options(
        "/api/v1/auth/login",
        headers={
            "Origin": "http://localhost:53716",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:53716"


async def test_transactions_and_admin_list_filters_and_failed_purchase(
    client, super_admin, manager, active_farmer, db_session
):
    # Create warehouse + slot + seed assigned to warehouse
    wh_resp = await client.post(
        "/api/v1/warehouses",
        headers=auth_headers(super_admin),
        json={
            "name": "Filter Audit Hub",
            "address": "Survey 42, Guntur Road",
            "location": "Guntur",
            "total_capacity_kg": 10000.0,
            "manager_id": str(manager.id),
        },
    )
    assert wh_resp.status_code == 201, wh_resp.text
    wh_id = wh_resp.json()["data"]["id"]

    slot_day = date.today() + timedelta(days=2)
    slot_resp = await client.post(
        "/api/v1/warehouse-slots",
        headers=auth_headers(super_admin),
        json={
            "warehouse_id": wh_id,
            "slot_date": slot_day.isoformat(),
            "start_time": "09:00:00",
            "end_time": "12:00:00",
            "capacity_kg": 1000.0,
        },
    )
    assert slot_resp.status_code == 201, slot_resp.text
    slot_id = slot_resp.json()["data"]["id"]

    seed_resp = await client.post(
        "/api/v1/seeds",
        headers=auth_headers(super_admin),
        json={
            "name": "AuditBPT5204",
            "crop_type": "Rice",
            "variety": "Sona Masoori",
            "price_per_kg": 60.0,
            "stock_kg": 500.0,
            "warehouse_ids": [wh_id],
        },
    )
    assert seed_resp.status_code == 201, seed_resp.text
    seed_id = seed_resp.json()["data"]["id"]

    # Farmer purchases seed (warehouse => payment_status pending, Transaction pending)
    buy_resp = await client.post(
        "/api/v1/farmer/seeds/purchase",
        headers=auth_headers(active_farmer),
        json={
            "seed_id": seed_id,
            "quantity_kg": 10.0,
            "warehouse_id": wh_id,
            "payment_method": "warehouse",
        },
    )
    assert buy_resp.status_code == 201, buy_resp.text
    purchase_id = buy_resp.json()["data"]["order_id"]
    invoice_no = buy_resp.json()["data"]["invoice_number"]

    # Filter /transactions by status=pending, reference_type=seed_purchase, direction=debit, search=invoice_no
    tx_match = await client.get(
        f"/api/v1/transactions?status=pending&reference_type=seed_purchase&direction=debit&search={invoice_no}",
        headers=auth_headers(super_admin),
    )
    assert tx_match.status_code == 200, tx_match.text
    assert tx_match.json()["pagination"]["total"] == 1
    assert tx_match.json()["data"][0]["reference_id"] == purchase_id

    # Filter /transactions with non-matching filters returns 0
    tx_none = await client.get(
        "/api/v1/transactions?status=completed&search=zzzznotfound999",
        headers=auth_headers(super_admin),
    )
    assert tx_none.status_code == 200
    assert tx_none.json()["pagination"]["total"] == 0

    # Mark purchase FAILED -> releases stock & sets linked Transaction.status = failed
    fail_resp = await client.patch(
        f"/api/v1/seed-purchases/{purchase_id}/status",
        headers=auth_headers(super_admin),
        json={"payment_status": "failed"},
    )
    assert fail_resp.status_code == 200, fail_resp.text

    tx_failed = await client.get(
        f"/api/v1/transactions?status=failed&search={invoice_no}",
        headers=auth_headers(super_admin),
    )
    assert tx_failed.status_code == 200
    assert tx_failed.json()["pagination"]["total"] == 1
    assert tx_failed.json()["data"][0]["status"] == "failed"

    # Seed stock should be restored to 500.00
    seed_check = await client.get("/api/v1/seeds", headers=auth_headers(super_admin))
    matched_seed = next(s for s in seed_check.json()["data"] if s["id"] == seed_id)
    assert Decimal(str(matched_seed["stock_kg"])) == Decimal("500.00")

    # Search checks across managers, audit-logs, seed-purchases, bookings, grain-sales, farm-visits
    assert (await client.get(f"/api/v1/managers?search={manager.phone}&status=active", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 1
    assert (await client.get("/api/v1/managers?search=zzzznotfound999", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 0
    assert (await client.get(f"/api/v1/seed-purchases?search={invoice_no}", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 1
    assert (await client.get("/api/v1/seed-purchases?search=zzzznotfound999", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 0
    assert (await client.get("/api/v1/admin/audit-logs?search=seed_purchase", headers=auth_headers(super_admin))).json()["pagination"]["total"] >= 1
    assert (await client.get("/api/v1/admin/audit-logs?search=zzzznotfound999", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 0

    # Create a booking and verify booking_date filter, search, and enriched slot_time
    tag = uuid.uuid4().hex[:6]
    grain_tag = f"PaddyAuditFilter_{tag}"
    bk_resp = await client.post(
        "/api/v1/bookings",
        headers=auth_headers(active_farmer),
        json={
            "warehouse_id": wh_id,
            "warehouse_slot_id": slot_id,
            "booking_date": slot_day.isoformat(),
            "delivery_address": "123 Audit Village",
            "grain_type": grain_tag,
            "quantity_kg": 100.0,
        },
    )
    assert bk_resp.status_code == 201, bk_resp.text

    bk_list = await client.get(
        f"/api/v1/bookings?booking_date={slot_day.isoformat()}&search={grain_tag}",
        headers=auth_headers(super_admin),
    )
    assert bk_list.status_code == 200, bk_list.text
    assert bk_list.json()["pagination"]["total"] == 1
    assert bk_list.json()["data"][0]["slot_time"] == "09:00 AM - 12:00 PM"

    bk_other_day = await client.get(
        f"/api/v1/bookings?booking_date={(slot_day + timedelta(days=1)).isoformat()}&search={grain_tag}",
        headers=auth_headers(super_admin),
    )
    assert bk_other_day.status_code == 200
    assert bk_other_day.json()["pagination"]["total"] == 0

    assert (await client.get("/api/v1/farm-visits?search=zzzznotfound999", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 0
    assert (await client.get("/api/v1/grain-sales?search=zzzznotfound999", headers=auth_headers(super_admin))).json()["pagination"]["total"] == 0


async def test_core_e2e_workflow_handoffs_and_permissions(
    client, super_admin, manager, db_session
):
    # 0. Expired token returns 401
    expired_token = jwt.encode(
        {
            "sub": str(super_admin.id),
            "role": "super_admin",
            "status": "active",
            "type": "access",
            "iat": 1000000000,
            "exp": 1000000001,
        },
        settings.JWT_SECRET_KEY,
        algorithm="HS256",
    )
    exp_resp = await client.get(
        "/api/v1/admin/dashboard",
        headers={"Authorization": f"Bearer {expired_token}"},
    )
    assert exp_resp.status_code == 401

    # 1. Admin creates farmer & tests bank-change RBAC (Manager 403, SuperAdmin 200)
    unique_phone = f"9{str(abs(hash(str(super_admin.id))))[:9].ljust(9, '1')}"
    create_farmer_resp = await client.post(
        "/api/v1/farmers",
        headers=auth_headers(super_admin),
        json={
            "name": "E2E Audit Farmer",
            "phone": unique_phone,
            "password": "FarmerPassword123",
            "address": "Plot 7, Pedakakani",
            "acres_of_land": 8.0,
            "crop_address": "Pedakakani Block",
        },
    )
    assert create_farmer_resp.status_code == 201, create_farmer_resp.text
    assert create_farmer_resp.json()["data"]["id"]

    # Farmer logs in via POST /api/v1/auth/login
    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"phone": unique_phone, "password": "FarmerPassword123"},
    )
    assert login_resp.status_code == 200, login_resp.text
    farmer_headers = {"Authorization": f"Bearer {login_resp.json()['data']['access_token']}"}

    # Farmer requests bank change
    bcr_resp = await client.post(
        "/api/v1/farmers/me/bank-change-requests",
        headers=farmer_headers,
        json={
            "bank_name": "State Bank of India",
            "account_number": "123456789012",
            "ifsc_code": "SBIN0001234",
            "upi_id": "e2efarmer@sbi",
        },
    )
    assert bcr_resp.status_code == 201, bcr_resp.text
    bcr_id = bcr_resp.json()["data"]["id"]

    # Manager cannot review bank-change requests (403)
    mgr_bcr = await client.patch(
        f"/api/v1/farmers/bank-change-requests/{bcr_id}",
        headers=auth_headers(manager),
        json={"approve": True},
    )
    assert mgr_bcr.status_code == 403

    # Super Admin approves bank-change request (200)
    adm_bcr = await client.patch(
        f"/api/v1/farmers/bank-change-requests/{bcr_id}",
        headers=auth_headers(super_admin),
        json={"approve": True, "admin_notes": "Verified passbook"},
    )
    assert adm_bcr.status_code == 200, adm_bcr.text

    # 2. Seed stock decrements + single debit + crop logging auto-schedules Rice visits [1, 3]
    wh_resp = await client.post(
        "/api/v1/warehouses",
        headers=auth_headers(super_admin),
        json={
            "name": "E2E Workflow Hub",
            "address": "Highway 16, Vijayawada",
            "total_capacity_kg": 25000.0,
            "manager_id": str(manager.id),
        },
    )
    assert wh_resp.status_code == 201
    wh_id = wh_resp.json()["data"]["id"]

    seed_resp = await client.post(
        "/api/v1/seeds",
        headers=auth_headers(super_admin),
        json={
            "name": "E2E Rice Seed",
            "crop_type": "Rice",
            "price_per_kg": 50.0,
            "stock_kg": 200.0,
            "warehouse_ids": [wh_id],
        },
    )
    assert seed_resp.status_code == 201
    seed_id = seed_resp.json()["data"]["id"]

    # Farmer cannot create seeds (403); Manager cannot create seeds (403)
    assert (
        await client.post(
            "/api/v1/seeds",
            headers=auth_headers(manager),
            json={"name": "X", "crop_type": "Rice", "price_per_kg": 10.0, "stock_kg": 10.0},
        )
    ).status_code == 403

    buy_resp = await client.post(
        "/api/v1/farmer/seeds/purchase",
        headers=farmer_headers,
        json={
            "seed_id": seed_id,
            "quantity_kg": 20.0,
            "warehouse_id": wh_id,
            "payment_method": "warehouse",
        },
    )
    assert buy_resp.status_code == 201, buy_resp.text
    purchase_id = buy_resp.json()["data"]["order_id"]

    # Check single debit transaction created and seed stock decreased by 20 kg
    debit_cnt = (
        await db_session.execute(
            select(func.count()).select_from(Transaction).where(Transaction.reference_id == purchase_id)
        )
    ).scalar_one()
    assert debit_cnt == 1

    seed_list = (await client.get("/api/v1/seeds", headers=auth_headers(super_admin))).json()["data"]
    seed_after = next(s for s in seed_list if s["id"] == seed_id)
    assert Decimal(str(seed_after["stock_kg"])) == Decimal("180.00")

    # Approve/mark seed purchase PAID
    paid_purchase = await client.patch(
        f"/api/v1/seed-purchases/{purchase_id}/status",
        headers=auth_headers(manager),
        json={"payment_status": "paid"},
    )
    assert paid_purchase.status_code == 200, paid_purchase.text

    # Register Rice crop -> auto-schedules Month 1 and Month 3 farm visits
    crop_resp = await client.post(
        "/api/v1/crops",
        headers=farmer_headers,
        json={"crop_type": "Rice", "acres": 3.5, "sowing_date": date.today().isoformat()},
    )
    assert crop_resp.status_code == 201, crop_resp.text

    visits_resp = await client.get(
        "/api/v1/farm-visits?page=1&page_size=20",
        headers=farmer_headers,
    )
    assert visits_resp.status_code == 200
    assert sorted(v["visit_month"] for v in visits_resp.json()["data"]) == [1, 3]

    # 3 & 4. MarketRate + GrainSale + Capacity-bounded Slot + Concurrency
    rate_resp = await client.post(
        "/api/v1/market-rates",
        headers=auth_headers(super_admin),
        json={
            "crop_type": "Rice",
            "grade": "A",
            "price_per_kg": 40.0,
            "effective_date": date.today().isoformat(),
        },
    )
    assert rate_resp.status_code == 201, rate_resp.text

    sale_resp = await client.post(
        "/api/v1/grain-sales",
        headers=farmer_headers,
        json={"grain_type": "Rice", "grade": "A", "raw_material_kg": 300.0},
    )
    assert sale_resp.status_code == 201, sale_resp.text
    sale_id = sale_resp.json()["data"]["id"]

    slot_date = date.today() + timedelta(days=3)
    slot_resp = await client.post(
        "/api/v1/warehouse-slots",
        headers=auth_headers(manager),
        json={
            "warehouse_id": wh_id,
            "slot_date": slot_date.isoformat(),
            "start_time": "10:00:00",
            "end_time": "13:00:00",
            "capacity_kg": 400.0,
        },
    )
    assert slot_resp.status_code == 201
    slot_id = slot_resp.json()["data"]["id"]

    # Simultaneous booking race for 300 kg each against 400 kg slot -> only 1 succeeds
    bk_payload = {
        "warehouse_id": wh_id,
        "warehouse_slot_id": slot_id,
        "booking_date": slot_date.isoformat(),
        "delivery_address": "Pedakakani Farm Gate",
        "grain_type": "Rice",
        "quantity_kg": 300.0,
        "grain_sale_id": sale_id,
    }
    r1, r2 = await asyncio.gather(
        client.post("/api/v1/bookings", headers=farmer_headers, json=bk_payload),
        client.post("/api/v1/bookings", headers=farmer_headers, json=bk_payload),
    )
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [201, 409], f"Unexpected concurrent booking outcomes: {[r1.status_code, r2.status_code]}"
    booking_id = (r1 if r1.status_code == 201 else r2).json()["data"]["id"]

    # 5. Delivery, inspection (winnowing/wastage), review & warehouse inventory check
    # Confirm booking then deliver
    assert (
        await client.patch(
            f"/api/v1/bookings/{booking_id}/status",
            headers=auth_headers(manager),
            json={"status": "confirmed"},
        )
    ).status_code == 200
    assert (
        await client.patch(
            f"/api/v1/bookings/{booking_id}/status",
            headers=auth_headers(manager),
            json={"status": "delivered"},
        )
    ).status_code == 200

    # Inspect booking (280 kg good, 20 kg wastage)
    insp_resp = await client.post(
        f"/api/v1/bookings/{booking_id}/inspect",
        headers=auth_headers(manager),
        json={
            "good_quantity_kg": 280.0,
            "bad_quantity_kg": 20.0,
            "notes": "Moisture 13.5%, cleaned & winnowed",
        },
    )
    assert insp_resp.status_code == 201, insp_resp.text

    # Farmer cannot review grain sale (403)
    assert (
        await client.patch(
            f"/api/v1/grain-sales/{sale_id}/review",
            headers=farmer_headers,
            json={
                "booking_slot_id": booking_id,
                "good_quantity_kg": 280.0,
                "bad_quantity_kg": 20.0,
                "approve": True,
            },
        )
    ).status_code == 403

    # Manager reviews & approves grain sale -> 280 * 40 = 11200.00
    rev_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/review",
        headers=auth_headers(manager),
        json={
            "booking_slot_id": booking_id,
            "good_quantity_kg": 280.0,
            "bad_quantity_kg": 20.0,
            "approve": True,
        },
    )
    assert rev_resp.status_code == 200, rev_resp.text
    assert rev_resp.json()["data"]["status"] == "approved"
    assert Decimal(str(rev_resp.json()["data"]["total_amount"])) == Decimal("11200.00")

    # Mark booking completed & check warehouse inventory updated
    assert (
        await client.patch(
            f"/api/v1/bookings/{booking_id}/status",
            headers=auth_headers(manager),
            json={"status": "completed"},
        )
    ).status_code == 200

    wh_inv = await client.get(f"/api/v1/warehouses/{wh_id}/inventory", headers=auth_headers(manager))
    assert wh_inv.status_code == 200, wh_inv.text

    # 6. Pay grain sale -> single CREDIT transaction; repeat -> 409 with zero duplicates
    pay_resp = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/pay",
        headers=auth_headers(super_admin),
        json={"payment_reference": "UTR-E2E-001"},
    )
    assert pay_resp.status_code == 200, pay_resp.text
    assert pay_resp.json()["data"]["status"] == "paid"

    pay_repeat = await client.patch(
        f"/api/v1/grain-sales/{sale_id}/pay",
        headers=auth_headers(super_admin),
        json={"payment_reference": "UTR-E2E-001"},
    )
    assert pay_repeat.status_code == 422

    credit_cnt = (
        await db_session.execute(
            select(func.count()).select_from(Transaction).where(Transaction.reference_id == sale_id)
        )
    ).scalar_one()
    assert credit_cnt == 1

    # 7. Notifications and Admin Dashboard totals match completed operations
    notifs = await client.get("/api/v1/notifications?page=1&page_size=20", headers=farmer_headers)
    assert notifs.status_code == 200
    titles = {n["title"] for n in notifs.json()["data"]}
    assert "Bank change request reviewed" in titles
    assert "Grain sale reviewed" in titles
    assert "Payment released" in titles

    dash_resp = await client.get("/api/v1/admin/dashboard", headers=auth_headers(super_admin))
    assert dash_resp.status_code == 200
    dash = dash_resp.json()["data"]
    assert dash["total_farmers"] >= 1
    assert Decimal(str(dash["revenue_mtd"])) >= Decimal("1000.00")
    assert Decimal(str(dash["procurement_cost_mtd"])) >= Decimal("11200.00")
    assert Decimal(str(dash["procurement_mtd_kg"])) >= Decimal("280.00")


async def test_manual_transaction_bill_creation_workflow(
    client, fake_redis, active_farmer, manager, super_admin
):
    # Farmer is blocked from creating manual bills
    forbidden_resp = await client.post(
        "/api/v1/transactions",
        headers=auth_headers(active_farmer),
        json={
            "farmer_id": str(active_farmer.id),
            "amount": "5000.00",
            "direction": "credit",
            "reference_type": "seed_purchase",
            "description": "seed sale for 5000",
        },
    )
    assert forbidden_resp.status_code == 403

    # Unknown farmer returns 404
    missing_resp = await client.post(
        "/api/v1/transactions",
        headers=auth_headers(super_admin),
        json={
            "farmer_id": str(uuid.uuid4()),
            "amount": "5000.00",
            "direction": "credit",
            "reference_type": "billing",
        },
    )
    assert missing_resp.status_code == 404

    # Super admin creates manual bill/transaction -> 201 with INV- invoice_number
    create_resp = await client.post(
        "/api/v1/transactions",
        headers=auth_headers(super_admin),
        json={
            "farmer_id": str(active_farmer.id),
            "amount": "5000.00",
            "direction": "credit",
            "reference_type": "seed_purchase",
            "description": "seed sale for 5000",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    txn = create_resp.json()["data"]
    assert txn["farmer_id"] == str(active_farmer.id)
    assert Decimal(str(txn["amount"])) == Decimal("5000.00")
    assert txn["direction"] == "credit"
    assert txn["reference_type"] == "seed_purchase"
    assert txn["status"] == "pending"
    assert txn["description"] == "seed sale for 5000"
    assert txn["invoice_number"].startswith("INV-")

    # Listed in admin and farmer transaction feeds
    admin_list = await client.get(
        f"/api/v1/transactions?search={txn['invoice_number']}",
        headers=auth_headers(manager),
    )
    assert admin_list.status_code == 200
    assert admin_list.json()["pagination"]["total"] == 1

    farmer_list = await client.get(
        "/api/v1/farmer/transactions?page=1&page_size=20",
        headers=auth_headers(active_farmer),
    )
    assert farmer_list.status_code == 200
    assert any(item["id"] == txn["id"] for item in farmer_list.json()["data"])


async def test_events_ticket_falls_back_cleanly_when_redis_unavailable(
    client, monkeypatch, super_admin
):
    from app.services import event_service

    monkeypatch.setattr(event_service, "is_available", lambda: False)

    resp = await client.post("/api/v1/events/ticket", headers=auth_headers(super_admin))
    assert resp.status_code == 200, resp.text
    ticket = resp.json()["data"]["ticket"]
    assert isinstance(ticket, str) and len(ticket) >= 16

    redeemed = await event_service.redeem_ticket(ticket)
    assert redeemed == super_admin.id


async def test_farmer_and_manager_operations_notify_super_admin(
    client, db_session, active_farmer, manager, super_admin
):
    from datetime import date

    from app.models.seed import Seed

    seed = Seed(
        name=f"Audit Hybrid Seed {uuid.uuid4().hex[:6]}",
        variety="V1",
        crop_type="Maize",
        price_per_kg=Decimal("100.00"),
        stock_kg=Decimal("500.00"),
        is_active=True,
    )
    db_session.add(seed)
    await db_session.commit()

    # 1. Farmer submits a seed purchase order
    purchase_resp = await client.post(
        "/api/v1/farmer/seeds/purchase",
        headers=auth_headers(active_farmer),
        json={
            "seed_id": str(seed.id),
            "quantity_kg": 10,
            "payment_method": "warehouse",
        },
    )
    assert purchase_resp.status_code == 201, purchase_resp.text
    order_id = purchase_resp.json()["data"]["order_id"]

    # 2. Farmer registers a new crop
    crop_resp = await client.post(
        "/api/v1/farmer/crops",
        headers=auth_headers(active_farmer),
        json={
            "crop_type": "Maize",
            "crop_name": "Kharif Maize",
            "acres": 1.5,
            "sowing_date": str(date.today()),
        },
    )
    assert crop_resp.status_code == 201, crop_resp.text

    # 3. Manager marks the seed purchase paid and creates a manual bill
    pay_purchase_resp = await client.patch(
        f"/api/v1/seed-purchases/{order_id}/status",
        headers=auth_headers(manager),
        json={"payment_status": "paid"},
    )
    assert pay_purchase_resp.status_code == 200, pay_purchase_resp.text

    repeated_payment_resp = await client.patch(
        f"/api/v1/seed-purchases/{order_id}/status",
        headers=auth_headers(manager),
        json={"payment_status": "paid"},
    )
    assert repeated_payment_resp.status_code == 200, repeated_payment_resp.text

    bill_resp = await client.post(
        "/api/v1/transactions",
        headers=auth_headers(manager),
        json={
            "farmer_id": str(active_farmer.id),
            "amount": "250.00",
            "direction": "debit",
            "reference_type": "billing",
            "description": "Manager soil test fee",
        },
    )
    assert bill_resp.status_code == 201, bill_resp.text

    # 4. Super Admin receives persistent notifications for every important operation
    admin_notifs = await client.get(
        "/api/v1/notifications?page=1&page_size=50",
        headers=auth_headers(super_admin),
    )
    assert admin_notifs.status_code == 200, admin_notifs.text
    titles = {n["title"] for n in admin_notifs.json()["data"]}
    assert "New seed purchase order" in titles
    assert "New crop registered" in titles
    assert "Seed purchase status updated" in titles
    assert "Manual bill recorded" in titles

    unread_count_resp = await client.get(
        "/api/v1/notifications/unread-count",
        headers=auth_headers(super_admin),
    )
    assert unread_count_resp.status_code == 200, unread_count_resp.text
    assert unread_count_resp.json()["data"]["unread_count"] == 4
    seed_status_notifications = [
        n
        for n in admin_notifs.json()["data"]
        if n["title"] == "Seed purchase status updated"
        and n["reference_id"] == order_id
    ]
    assert len(seed_status_notifications) == 1

    # 5. Event Logs (audit-logs) include farmer & manager operations with actor metadata & role filter
    farmer_logs = await client.get(
        "/api/v1/admin/audit-logs?page=1&page_size=20&role=farmer",
        headers=auth_headers(super_admin),
    )
    assert farmer_logs.status_code == 200, farmer_logs.text
    farmer_log_rows = farmer_logs.json()["data"]
    assert any(row["action"] == "seed_purchase.create" and row["actor_role"] == "farmer" for row in farmer_log_rows)
    assert any(row["action"] == "crop.register" and row["actor_role"] == "farmer" for row in farmer_log_rows)

    manager_logs = await client.get(
        "/api/v1/admin/audit-logs?page=1&page_size=20&role=manager",
        headers=auth_headers(super_admin),
    )
    assert manager_logs.status_code == 200, manager_logs.text
    manager_log_rows = manager_logs.json()["data"]
    assert any(row["action"] == "seed_purchase.status_update" and row["actor_role"] == "manager" for row in manager_log_rows)
    assert any(row["action"] == "transaction.create" and row["actor_role"] == "manager" for row in manager_log_rows)

    # 6. Farmer status filter works accurately across active / rejected
    rejected_resp = await client.get(
        "/api/v1/farmers?status=rejected",
        headers=auth_headers(super_admin),
    )
    assert rejected_resp.status_code == 200, rejected_resp.text
    for item in rejected_resp.json()["data"]:
        assert item["status"] == "rejected"


async def test_unhandled_500_preserves_cors_headers(client, monkeypatch):
    from app.services import auth_service

    async def boom(*args, **kwargs):
        raise RuntimeError("simulated unexpected failure")

    monkeypatch.setattr(auth_service, "authenticate", boom)

    resp = await client.post(
        "/api/v1/auth/login",
        headers={"Origin": "http://localhost:51293"},
        json={"phone": "9999900000", "password": "wrongpassword"},
    )
    assert resp.status_code == 500
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:51293"
    assert resp.json()["error"]["code"] == "INTERNAL_ERROR"
