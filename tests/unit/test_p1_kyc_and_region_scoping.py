import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, hash_password
from app.integrations import storage
from app.models.crop import Crop
from app.models.enums import UserRole, UserStatus
from app.models.user import FarmerProfile, StaffProfile, User


async def _make_farmer(db: AsyncSession, *, name: str, phone: str, district: str, state: str = "Maharashtra") -> User:
    u = User(
        name=name,
        phone=phone,
        email=f"{phone}@example.com",
        password_hash=hash_password("Pass@1234"),
        role=UserRole.FARMER,
        status=UserStatus.ACTIVE,
        first_login=False,
    )
    db.add(u)
    await db.flush()
    db.add(
        FarmerProfile(
            user_id=u.id,
            district=district,
            state=state,
            address=f"{district}, {state}",
            acres_of_land=Decimal("5.0"),
        )
    )
    await db.flush()
    return u


async def _make_manager(db: AsyncSession, *, name: str, phone: str, region: str | None) -> User:
    u = User(
        name=name,
        phone=phone,
        email=f"{phone}@example.com",
        password_hash=hash_password("Pass@1234"),
        role=UserRole.MANAGER,
        status=UserStatus.ACTIVE,
        first_login=False,
    )
    db.add(u)
    await db.flush()
    db.add(StaffProfile(user_id=u.id, assigned_region=region, department="Field Ops"))
    await db.flush()
    return u


@pytest.mark.asyncio
async def test_admin_can_upload_and_list_farmer_kyc_documents(
    client: AsyncClient, db_session: AsyncSession, super_admin: User, monkeypatch
):
    suffix = uuid.uuid4().hex[:6]
    farmer = await _make_farmer(db_session, name="KYC Farmer", phone=f"9811{suffix}", district="Pune")
    await db_session.commit()

    async def fake_upload(**kwargs):
        return {
            "object_path": f"farmer-documents/{kwargs['object_name']}.pdf",
            "size_bytes": len(kwargs["data"]),
        }

    monkeypatch.setattr(storage, "upload_bytes", fake_upload)
    monkeypatch.setattr(
        storage,
        "read_url",
        lambda path: f"https://signed.example/{path}?X-Amz-Expires=900" if path else None,
    )
    monkeypatch.setattr(
        storage,
        "presigned_download_url",
        lambda path: f"https://signed.example/{path}?X-Amz-Expires=900",
    )

    token = create_access_token(
        user_id=super_admin.id, role=super_admin.role.value, status=super_admin.status.value
    )
    headers = {"Authorization": f"Bearer {token}"}

    upload_resp = await client.post(
        f"/api/v1/farmers/{farmer.id}/documents",
        headers=headers,
        files={"file": ("aadhaar.pdf", b"%PDF-1.4 sample", "application/pdf")},
        data={"doc_type": "aadhaar"},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    uploaded = upload_resp.json()["data"]
    assert uploaded["document_type"] == "aadhaar"
    assert uploaded["url"].endswith("X-Amz-Expires=900")

    list_resp = await client.get(f"/api/v1/farmers/{farmer.id}/documents", headers=headers)
    assert list_resp.status_code == 200, list_resp.text
    docs = list_resp.json()["data"]
    assert len(docs) == 1
    assert docs[0]["id"] == uploaded["id"]
    assert docs[0]["url"].endswith("X-Amz-Expires=900")


@pytest.mark.asyncio
async def test_regional_manager_scoping_filters_farmers_crops_and_blocks_cross_region(
    client: AsyncClient, db_session: AsyncSession, super_admin: User
):
    s = uuid.uuid4().hex[:5]
    pune_farmer = await _make_farmer(db_session, name=f"Pune {s} Farmer", phone=f"9821{s}", district="Pune")
    nagpur_farmer = await _make_farmer(db_session, name=f"Nagpur {s} Farmer", phone=f"9822{s}", district="Nagpur")

    db_session.add_all([
        Crop(farmer_id=pune_farmer.id, crop_type="Wheat", crop_name="Wheat", sowing_date=date.today(), acres=Decimal("2")),
        Crop(farmer_id=nagpur_farmer.id, crop_type="Cotton", crop_name="Cotton", sowing_date=date.today(), acres=Decimal("3")),
    ])
    pune_mgr = await _make_manager(db_session, name="Pune Mgr", phone=f"9823{s}", region="Pune")
    unscoped_mgr = await _make_manager(db_session, name="Global Mgr", phone=f"9824{s}", region=None)
    await db_session.commit()

    pune_headers = {"Authorization": f"Bearer {create_access_token(user_id=pune_mgr.id, role='manager', status='active')}"}
    unscoped_headers = {"Authorization": f"Bearer {create_access_token(user_id=unscoped_mgr.id, role='manager', status='active')}"}
    admin_headers = {"Authorization": f"Bearer {create_access_token(user_id=super_admin.id, role='super_admin', status='active')}"}

    # Pune manager sees only Pune farmer & Pune crop
    farmers_resp = await client.get("/api/v1/farmers?page_size=50", headers=pune_headers)
    assert farmers_resp.status_code == 200
    farmer_ids = {f["id"] for f in farmers_resp.json()["data"]}
    assert str(pune_farmer.id) in farmer_ids
    assert str(nagpur_farmer.id) not in farmer_ids

    crops_resp = await client.get("/api/v1/crops?page_size=50", headers=pune_headers)
    assert crops_resp.status_code == 200
    crop_farmers = {c["farmer_id"] for c in crops_resp.json()["data"]}
    assert str(pune_farmer.id) in crop_farmers
    assert str(nagpur_farmer.id) not in crop_farmers

    # Cross-region detail & docs blocked with 403
    blocked_detail = await client.get(f"/api/v1/farmers/{nagpur_farmer.id}", headers=pune_headers)
    assert blocked_detail.status_code == 403
    blocked_docs = await client.get(f"/api/v1/farmers/{nagpur_farmer.id}/documents", headers=pune_headers)
    assert blocked_docs.status_code == 403

    # Unscoped manager & super_admin see both
    for hdrs in (unscoped_headers, admin_headers):
        all_resp = await client.get("/api/v1/farmers?page_size=50", headers=hdrs)
        assert all_resp.status_code == 200
        ids = {f["id"] for f in all_resp.json()["data"]}
        assert {str(pune_farmer.id), str(nagpur_farmer.id)}.issubset(ids)

    # Whitelisted sorting checks (?sort=name&order=asc/desc and unknown sort column fallback)
    asc_resp = await client.get(f"/api/v1/farmers?page_size=50&search={s}&sort=name&order=asc", headers=admin_headers)
    desc_resp = await client.get(f"/api/v1/farmers?page_size=50&search={s}&sort=name&order=desc", headers=admin_headers)
    invalid_resp = await client.get(f"/api/v1/farmers?page_size=50&search={s}&sort=password_hash&order=asc", headers=admin_headers)
    assert asc_resp.status_code == 200
    assert desc_resp.status_code == 200
    assert invalid_resp.status_code == 200
    asc_names = [f["name"] for f in asc_resp.json()["data"] if f["id"] in {str(pune_farmer.id), str(nagpur_farmer.id)}]
    desc_names = [f["name"] for f in desc_resp.json()["data"] if f["id"] in {str(pune_farmer.id), str(nagpur_farmer.id)}]
    assert asc_names == [f"Nagpur {s} Farmer", f"Pune {s} Farmer"]
    assert desc_names == [f"Pune {s} Farmer", f"Nagpur {s} Farmer"]
