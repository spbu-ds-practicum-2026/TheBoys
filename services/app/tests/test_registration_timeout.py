import time
from uuid import uuid4

import httpx
import pytest



@pytest.mark.asyncio
async def test_expired_registration_cannot_create_account(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "test-internal-secret")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret")
    from services.app.main import app, db

    login = f"late_{uuid4().hex[:12]}"

    async def unexpected_insert(*args):
        pytest.fail("Expired registration reached the database insert")

    monkeypatch.setattr(db, "create_user", unexpected_insert)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/register",
            json={"login": login, "password": "ChaosPass_123!"},
            headers={"X-Proxy-Started": str(time.time() - 20)},
        )
    assert response.status_code == 503
    assert response.json()["code"] == "REGISTRATION_TIMEOUT"
    assert "session" not in response.cookies
