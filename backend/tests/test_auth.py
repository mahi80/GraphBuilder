import pytest

from graphbuilder.auth import hash_password
from graphbuilder.config import get_settings


@pytest.fixture
def local_auth(client, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "auth_mode", "local")
    monkeypatch.setattr(st, "local_users", f"demo:demo:admin,val:{hash_password('s3cret!')}:viewer")
    client.cookies.clear()
    yield client
    client.cookies.clear()


def test_login_flow_with_demo_user(local_auth):
    c = local_auth
    assert c.get("/api/auth/config").json() == {"mode": "local", "demo_hint": "demo / demo", "sso": False, "sso_login": "/api/auth/oidc/login"}
    assert c.get("/api/health").status_code == 200                      # health stays public
    assert c.get("/api/workspaces").status_code == 401                  # everything else needs a session
    assert c.post("/api/auth/login", json={"username": "demo", "password": "nope"}).status_code == 401

    r = c.post("/api/auth/login", json={"username": "demo", "password": "demo"})
    assert r.status_code == 200 and r.json() == {"user": "demo", "roles": ["admin"]}
    cookie = r.headers["set-cookie"].lower()
    assert "gb_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert c.get("/api/auth/me").json()["user"] == "demo"
    assert c.post("/api/workspaces", json={"id": "authws", "name": "A"}).status_code == 201

    c.post("/api/auth/logout")
    c.cookies.clear()
    assert c.get("/api/workspaces").status_code == 401


def test_hashed_password_and_roles(local_auth):
    c = local_auth
    assert c.post("/api/auth/login", json={"username": "val", "password": "s3cret!"}).status_code == 200
    assert c.get("/api/workspaces").status_code == 200                   # viewer can read
    assert c.post("/api/workspaces", json={"id": "x1", "name": "x"}).status_code == 403   # but not create
    c.cookies.clear()
    c.cookies.set("gb_session", "forged.token.value")
    assert c.get("/api/workspaces").status_code == 401


def test_bearer_token_also_accepted(local_auth):
    tok = local_auth.post("/api/auth/login", json={"username": "demo", "password": "demo"}).cookies.get("gb_session")
    local_auth.cookies.clear()
    assert local_auth.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"}).json()["user"] == "demo"
