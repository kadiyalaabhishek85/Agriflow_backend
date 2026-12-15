"""Integration tests for farmer profile change approval workflow."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.security import create_access_token
from app.models.ledger import Notification, ProfileChangeRequest
from app.models.user import FarmerProfile, User


def _auth_header(user: User) -> dict[str, str]:
    token = create_access_token(
        user_id=user.id,
        role=user.role.value,
        status=user.status.value,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_profile_change_approval_full_flow(
    client, db_session, active_farmer, super_admin, manager
):
    farmer_headers = _auth_header(active_farmer)
    admin_headers = _auth_header(super_admin)
    manager_headers = _auth_header(manager)

    # Set initial approved land size to 2.00 acres
    prof_res = await db_session.execute(
        select(FarmerProfile).where(FarmerProfile.user_id == active_farmer.id)
    )
    profile = prof_res.scalar_one()
    profile.total_land_acres = 2.0
    await db_session.commit()

    # 1. No-op update should not create a request
    noop_resp = await client.patch(
        "/api/v1/farmer/profile",
        headers=farmer_headers,
        json={"acres_of_land": 2.0},
    )
    assert noop_resp.status_code == 200
    assert noop_resp.json()["message"] == "No changes detected."
    assert noop_resp.json()["pending_request"] is None

    # 2. Submit land size change 2.00 -> 3.50 acres
    submit_resp = await client.patch(
        "/api/v1/farmer/profile",
        headers=farmer_headers,
        json={"acres_of_land": 3.5},
    )
    assert submit_resp.status_code == 200
    submit_data = submit_resp.json()
    assert submit_data["message"] == "Your changes were submitted for approval."
    req_id = submit_data["pending_request"]["id"]
    assert submit_data["pending_request"]["status"] == "pending"
    assert submit_data["pending_request"]["changes"] == [
        {
            "field": "total_land_acres",
            "label": "Land Size",
            "current": "2.00 acres",
            "requested": "3.50 acres",
            "change_type": "modified",
        }
    ]
    # Approved profile must still show 2.00 acres while pending
    assert submit_data["profile"]["acres_of_land"] == 2.0

    # 3. Duplicate submission / repeated tap returns same pending request without duplicating
    dup_resp = await client.patch(
        "/api/v1/farmer/profile",
        headers=farmer_headers,
        json={"acres_of_land": 3.5},
    )
    assert dup_resp.status_code == 200
    assert dup_resp.json()["pending_request"]["id"] == req_id

    pending_rows = (
        await db_session.execute(
            select(ProfileChangeRequest).where(
                ProfileChangeRequest.farmer_id == active_farmer.id,
                ProfileChangeRequest.status == "pending",
            )
        )
    ).scalars().all()
    assert len(pending_rows) == 1

    # 4. Pending farmers list in Admin API includes farmer with pending_profile_request
    list_resp = await client.get(
        "/api/v1/farmers?status=pending",
        headers=admin_headers,
    )
    assert list_resp.status_code == 200
    items = list_resp.json()["data"]
    matched = [f for f in items if f["id"] == str(active_farmer.id)]
    assert len(matched) == 1
    assert matched[0]["pending_profile_request"]["id"] == req_id

    # 5. Manager is forbidden from reviewing profile change requests
    mgr_resp = await client.patch(
        f"/api/v1/farmers/profile-change-requests/{req_id}",
        headers=manager_headers,
        json={"status": "approved"},
    )
    assert mgr_resp.status_code == 403

    # 6. Admin approves the request -> atomically updates profile & notifies farmer
    approve_resp = await client.patch(
        f"/api/v1/farmers/profile-change-requests/{req_id}",
        headers=admin_headers,
        json={"status": "approved"},
    )
    assert approve_resp.status_code == 200
    assert approve_resp.json()["status"] == "approved"
    assert approve_resp.json()["reviewed_by_id"] == str(super_admin.id)

    # Farmer GET profile now reflects 3.5 acres
    get_prof_resp = await client.get("/api/v1/farmer/profile", headers=farmer_headers)
    assert get_prof_resp.status_code == 200
    assert get_prof_resp.json()["acres_of_land"] == 3.5

    # Farmer notification was created
    notifs = (
        await db_session.execute(
            select(Notification).where(Notification.user_id == active_farmer.id)
        )
    ).scalars().all()
    assert any(
        n.body == "Your profile details have been approved and updated."
        for n in notifs
    )

    # 7. Double-approve guard returns 409
    double_resp = await client.patch(
        f"/api/v1/farmers/profile-change-requests/{req_id}",
        headers=admin_headers,
        json={"status": "approved"},
    )
    assert double_resp.status_code == 409


@pytest.mark.asyncio
async def test_profile_change_rejection_conflict_and_masking(
    client, db_session, active_farmer, super_admin
):
    farmer_headers = _auth_header(active_farmer)
    admin_headers = _auth_header(super_admin)

    # Set initial aadhaar and land size
    prof_res = await db_session.execute(
        select(FarmerProfile).where(FarmerProfile.user_id == active_farmer.id)
    )
    profile = prof_res.scalar_one()
    profile.total_land_acres = 2.0
    profile.aadhaar_number = "123456789012"
    await db_session.commit()

    # Submit aadhaar + land size change
    submit_resp = await client.patch(
        "/api/v1/farmer/profile",
        headers=farmer_headers,
        json={"acres_of_land": 4.0, "aadhaar_number": "999988887777"},
    )
    assert submit_resp.status_code == 200
    req_data = submit_resp.json()["pending_request"]
    req_id = req_data["id"]
    aadhaar_diff = next(c for c in req_data["changes"] if c["field"] == "aadhaar_number")
    assert aadhaar_diff["current"] == "********9012"
    assert aadhaar_diff["requested"] == "********7777"

    # Reject with reason -> keeps profile unchanged & notifies farmer with reason
    reject_resp = await client.patch(
        f"/api/v1/farmers/profile-change-requests/{req_id}",
        headers=admin_headers,
        json={"status": "rejected", "admin_notes": "Aadhaar mismatch"},
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"
    assert reject_resp.json()["admin_notes"] == "Aadhaar mismatch"

    await db_session.refresh(profile)
    assert profile.total_land_acres == 2.0
    assert profile.aadhaar_number == "123456789012"

    notifs = (
        await db_session.execute(
            select(Notification).where(Notification.user_id == active_farmer.id)
        )
    ).scalars().all()
    assert any("Aadhaar mismatch" in n.body for n in notifs)

    # Conflict guard: submit land size change 2.0 -> 5.0, then admin modifies live profile to 2.5
    submit2 = await client.patch(
        "/api/v1/farmer/profile",
        headers=farmer_headers,
        json={"acres_of_land": 5.0},
    )
    assert submit2.status_code == 200
    req2_id = submit2.json()["pending_request"]["id"]

    profile.total_land_acres = 2.5
    await db_session.commit()

    conflict_resp = await client.patch(
        f"/api/v1/farmers/profile-change-requests/{req2_id}",
        headers=admin_headers,
        json={"status": "approved"},
    )
    assert conflict_resp.status_code == 409


@pytest.mark.asyncio
async def test_new_registration_approval_still_works(
    client, db_session, pending_farmer, super_admin
):
    admin_headers = _auth_header(super_admin)
    resp = await client.patch(
        f"/api/v1/farmers/{pending_farmer.id}/approval",
        headers=admin_headers,
        json={"status": "active"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"
