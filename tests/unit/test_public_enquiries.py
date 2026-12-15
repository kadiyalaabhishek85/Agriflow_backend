import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_public_enquiry_persists_and_validates_phone(client: AsyncClient):
    bad = await client.post(
        "/api/v1/public/enquiries",
        json={"name": "Test", "phone": "123", "topic": "General"},
    )
    assert bad.status_code == 422

    ok = await client.post(
        "/api/v1/public/enquiries",
        json={
            "name": "Ramesh Kumar",
            "phone": "9876501234",
            "topic": "Farmer Registration",
            "message": "Please call me back.",
        },
    )
    assert ok.status_code == 201
    payload = ok.json()["data"]
    assert payload["submitted"] is True
    assert payload["phone"] == "9876501234"
