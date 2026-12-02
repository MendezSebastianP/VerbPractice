from __future__ import annotations

import re
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.security import MIN_PASSWORD_LENGTH


def _csrf(client: TestClient) -> str:
    return client.get("/api/bootstrap").json()["csrf_token"]


def test_api_login_is_rate_limited(client: TestClient, smoke_user):
    csrf_token = _csrf(client)
    payload = {"username": "nobody-" + uuid4().hex[:8], "password": "wrong-password", "csrf_token": csrf_token}
    statuses = [client.post("/api/auth/login", json=payload).status_code for _ in range(11)]
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429


def test_form_login_is_rate_limited(client: TestClient, smoke_user):
    page = client.get("/auth/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    data = {"username": "nobody-" + uuid4().hex[:8], "password": "wrong-password", "csrf_token": token}
    statuses = [client.post("/auth/login", data=data, follow_redirects=False).status_code for _ in range(11)]
    assert statuses[:10] == [200] * 10
    assert statuses[10] == 429


def test_api_register_rejects_short_password_and_is_rate_limited(client: TestClient, smoke_user):
    csrf_token = _csrf(client)
    short = "x" * (MIN_PASSWORD_LENGTH - 1)
    statuses = []
    for _ in range(6):
        response = client.post(
            "/api/auth/register",
            json={
                "username": "short-" + uuid4().hex[:8],
                "password": short,
                "confirm_password": short,
                "csrf_token": csrf_token,
            },
        )
        statuses.append(response.status_code)
        if response.status_code == 400:
            assert "at least" in response.json()["detail"]
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429


def test_form_register_rejects_short_password(client: TestClient, smoke_user):
    page = client.get("/auth/register")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/auth/register",
        data={
            "username": "short-" + uuid4().hex[:8],
            "password": "short",
            "confirm_password": "short",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert f"at least {MIN_PASSWORD_LENGTH} characters" in response.text
