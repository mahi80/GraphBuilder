"""Browser SSO: OIDC authorization code + PKCE against a mock identity provider."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from graphbuilder import oidc_login
from graphbuilder.config import get_settings

ISS = "https://login.example.com/tenant/v2.0"


@pytest.fixture
def idp(client, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    st = get_settings()
    for k, v in {"auth_mode": "oidc", "oidc_issuer": ISS, "oidc_client_id": "gb-web", "oidc_client_secret": "s3cret",
                 "oidc_roles_claim": "groups", "oidc_role_map": {"grp-plm-admins": "admin"}, "oidc_default_role": "",
                 "oidc_jwks_url": ISS + "/keys", "secret_key": "x" * 40}.items():
        monkeypatch.setattr(st, k, v)
    state = {"groups": ["grp-plm-admins"], "nonce": None, "challenge": None}

    def handler(req: httpx.Request):
        if req.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": ISS, "authorization_endpoint": ISS + "/authorize",
                                             "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/keys"})
        if req.url.path.endswith("/keys"):
            return httpx.Response(200, json={"keys": [jwk]})
        if req.url.path.endswith("/token"):
            form = parse_qs(req.content.decode())
            verifier = form["code_verifier"][0]
            ok = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            assert ok == state["challenge"] and form["client_secret"] == ["s3cret"] and form["code"] == ["the-code"]
            now = int(time.time())
            tok = jwt.encode({"iss": ISS, "aud": "gb-web", "sub": "u1", "email": "asha@contoso.com",
                              "groups": state["groups"], "nonce": state["nonce"], "iat": now, "exp": now + 300},
                             key, algorithm="RS256", headers={"kid": "k1"})
            return httpx.Response(200, json={"id_token": tok, "access_token": "at"})
        return httpx.Response(404)

    oidc_login.discovery.cache_clear()
    monkeypatch.setattr(oidc_login, "_http_client", httpx.Client(transport=httpx.MockTransport(handler)))
    yield state
    oidc_login.discovery.cache_clear()


def _start(client, state, nxt="/w/plm/review"):
    r = client.get(f"/api/auth/oidc/login?next={nxt}", follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(ISS + "/authorize") and q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["http://testserver/api/auth/oidc/callback"]
    state["nonce"], state["challenge"] = q["nonce"][0], q["code_challenge"][0]
    return q["state"][0]


def test_sso_round_trip_sets_session_and_maps_roles(client, idp):
    assert client.get("/api/auth/config").json()["sso"] is True
    assert client.get("/api/auth/me").status_code == 401
    st = _start(client, idp)
    r = client.get(f"/api/auth/oidc/callback?code=the-code&state={st}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/w/plm/review"
    me = client.get("/api/auth/me").json()
    assert me == {"user": "asha@contoso.com", "roles": ["admin"], "mode": "oidc"}
    assert client.get("/api/workspaces").status_code == 200          # session cookie works for the API too


def test_sso_rejects_bad_state_open_redirect_and_unmapped_users(client, idp):
    _start(client, idp)
    assert client.get("/api/auth/oidc/callback?code=the-code&state=forged", follow_redirects=False).status_code == 400
    st = _start(client, idp, nxt="//evil.example.com")
    idp["groups"] = ["some-other-group"]
    r = client.get(f"/api/auth/oidc/callback?code=the-code&state={st}", follow_redirects=False)
    assert r.status_code == 403 and "no GraphBuilder role" in r.text
    get_settings().oidc_default_role = "viewer"
    st = _start(client, idp, nxt="//evil.example.com")
    r = client.get(f"/api/auth/oidc/callback?code=the-code&state={st}", follow_redirects=False)
    assert r.headers["location"] == "/"                                    # never redirect off-site
    assert client.get("/api/auth/me").json()["roles"] == ["viewer"]


def test_roles_from_string_claims(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "oidc_roles_claim", "custom:groups")
    monkeypatch.setattr(st, "oidc_role_map", {"PLM-Editors": "editor"})
    monkeypatch.setattr(st, "oidc_default_role", "")
    assert oidc_login.roles_from_claims({"custom:groups": "[PLM-Editors, Finance]"}) == ["editor"]
    assert oidc_login.roles_from_claims({"roles": ["Admin"]}) == []        # role map set: only mapped values count
    monkeypatch.setattr(st, "oidc_role_map", {})
    assert oidc_login.roles_from_claims({"roles": ["Admin"]}) == ["admin"]  # no map: app roles named admin work
    assert oidc_login.roles_from_claims({"groups": ["unknown"]}) == []
