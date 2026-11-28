"""Coverage for auth.py (local / bearer JWT / role checks), oidc_login.py error paths and saml_login.py verifier,
metadata loading and ACS edge cases. Everything is local: generated keys, MockTransport, monkeypatched httpx.get."""

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from lxml import etree
from starlette.requests import Request

from graphbuilder import auth, oidc_login, saml_login
from graphbuilder.config import get_settings

from .test_saml import ACS, CERT_B64, IDP, METADATA, SAML, SP, response, sign, start, ts
from .test_saml import post as saml_post

SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"


def req(headers=None, scheme="http", host="testserver"):
    hs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "scheme": scheme, "server": (host, 80), "path": "/", "headers": hs,
                    "query_string": b""})


# ── auth.py ─────────────────────────────────────────────────────────────────

def test_passwords_and_local_users(monkeypatch):
    st = get_settings()
    assert auth._check_password("pbkdf2$notanint$salt$x", "pw") is False
    assert auth._check_password("plain", "plain") and not auth._check_password("plain", "other")
    monkeypatch.setattr(st, "local_users", " a:pw , :nouser:admin, broken, b:pw2:editor,")
    assert auth.local_users() == {"a": ("pw", "viewer"), "b": ("pw2", "editor")}
    assert auth.authenticate("b", "pw2").roles == ["editor"]
    assert auth.authenticate("b", "bad") is None and auth.authenticate("ghost", "x") is None
    assert auth.Principal("x").level == -1 and auth.Principal("x", ["viewer", "admin"]).level == 3


def test_prod_guards(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "env", "prod")
    monkeypatch.setattr(st, "secret_key", auth.DEFAULT_SECRET)
    with pytest.raises(HTTPException) as e:
        auth.issue_session(auth.Principal("u", ["admin"]))
    assert e.value.status_code == 500 and "GB_SECRET_KEY" in e.value.detail
    monkeypatch.setattr(st, "auth_mode", "none")
    with pytest.raises(HTTPException) as e:
        auth.get_principal(req())
    assert e.value.status_code == 500 and "not allowed in prod" in e.value.detail


def test_dev_user_and_require():
    p = auth.get_principal(req({"x-dev-user": "asha"}))
    assert (p.sub, p.roles) == ("asha", ["admin"])
    dep = auth.require("editor")
    assert dep(auth.Principal("e", ["editor"])).sub == "e"
    with pytest.raises(HTTPException) as e:
        dep(auth.Principal("v", ["viewer"]))
    assert e.value.status_code == 403 and e.value.detail == "requires role 'editor'"


def test_local_mode_tokens(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "auth_mode", "local")
    monkeypatch.setattr(st, "secret_key", "s" * 40)
    with pytest.raises(HTTPException) as e:
        auth.get_principal(req())
    assert e.value.detail == "not signed in"
    tok = auth.issue_session(auth.Principal("u1", ["reviewer"]))
    assert auth.get_principal(req({"authorization": f"Bearer {tok}"})).roles == ["reviewer"]
    assert auth.get_principal(req({"cookie": f"{auth.SESSION_COOKIE}={tok}"})).sub == "u1"
    with pytest.raises(HTTPException) as e:
        auth.get_principal(req({"authorization": "Bearer garbage"}))
    assert e.value.status_code == 401 and "expired or invalid" in e.value.detail


@pytest.fixture
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_oidc_bearer_tokens(monkeypatch, rsa_key):
    st = get_settings()
    for k, v in {"auth_mode": "oidc", "oidc_issuer": "https://iss", "oidc_audience": "api://gb",
                 "oidc_roles_claim": "cognito:groups", "secret_key": "s" * 40}.items():
        monkeypatch.setattr(st, k, v)

    class Jwks:
        def get_signing_key_from_jwt(self, token):
            return type("K", (), {"key": rsa_key.public_key()})()

    monkeypatch.setattr(auth, "_jwks", lambda: Jwks())

    def tok(**claims):
        now = int(time.time())
        return jwt.encode({"iss": "https://iss", "aud": "api://gb", "sub": "s1", "iat": now, "exp": now + 60, **claims},
                          rsa_key, algorithm="RS256")

    p = auth.get_principal(req({"authorization": f"Bearer {tok(**{'cognito:groups': 'GraphBuilder-Editor'})}"}))
    assert (p.sub, p.roles) == ("s1", ["editor"])
    p = auth.get_principal(req({"authorization": f"Bearer {tok(email='a@x', roles=['Admin'])}"}))
    assert (p.sub, p.roles) == ("a@x", ["admin"])
    p = auth.get_principal(req({"authorization": f"Bearer {tok(username='bob')}"}))
    assert (p.sub, p.roles, p.level) == ("bob", [], -1)
    with pytest.raises(HTTPException) as e:
        auth.get_principal(req({"authorization": f"Bearer {tok(aud='other')}"}))
    assert e.value.status_code == 401 and e.value.detail.startswith("invalid token:")
    with pytest.raises(HTTPException) as e:
        auth.get_principal(req())
    assert e.value.status_code == 401 and e.value.headers == {"WWW-Authenticate": "Bearer"}
    # browser with an SSO session cookie and no bearer header
    sess = auth.issue_session(auth.Principal("c", ["viewer"]))
    assert auth.get_principal(req({"cookie": f"{auth.SESSION_COOKIE}={sess}"})).sub == "c"
    # saml mode without an OIDC issuer ignores bearer headers and needs the cookie
    monkeypatch.setattr(st, "auth_mode", "saml")
    monkeypatch.setattr(st, "oidc_issuer", "")
    with pytest.raises(HTTPException):
        auth.get_principal(req({"authorization": f"Bearer {tok()}"}))


def test_jwks_client_is_cached(monkeypatch):
    monkeypatch.setattr(get_settings(), "oidc_jwks_url", "https://iss/keys")
    auth._jwks.cache_clear()
    try:
        c = auth._jwks()
        assert isinstance(c, jwt.PyJWKClient) and auth._jwks() is c and c.uri == "https://iss/keys"
    finally:
        auth._jwks.cache_clear()


# ── oidc_login.py ───────────────────────────────────────────────────────────

ISS = "https://login.example.com/t"


@pytest.fixture
def oidc(client, monkeypatch, rsa_key):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_key.public_key()))
    jwk.update({"kid": "k1"})
    st = get_settings()
    for k, v in {"auth_mode": "oidc", "oidc_issuer": ISS, "oidc_client_id": "gb", "oidc_client_secret": "",
                 "oidc_roles_claim": "roles", "oidc_role_map": {}, "oidc_default_role": "viewer",
                 "secret_key": "x" * 40, "public_url": ""}.items():
        monkeypatch.setattr(st, k, v)
    ctl = {"disc": 200, "keys": 200, "jwks": [jwk], "token": 200, "id_token": True, "nonce": None, "aud": "gb",
           "kid": "k1", "forms": []}

    def handler(r):
        p = r.url.path
        if p.endswith("openid-configuration"):
            if ctl["disc"] != 200:
                return httpx.Response(ctl["disc"])
            return httpx.Response(200, json={"issuer": ISS, "authorization_endpoint": ISS + "/authorize",
                                             "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/keys"})
        if p.endswith("/keys"):
            return httpx.Response(ctl["keys"], json={"keys": ctl["jwks"]})
        if p.endswith("/token"):
            ctl["forms"].append(parse_qs(r.content.decode()))
            if ctl["token"] != 200:
                return httpx.Response(ctl["token"], text="invalid_grant: code expired")
            if not ctl["id_token"]:
                return httpx.Response(200, json={"access_token": "at"})
            now = int(time.time())
            t = jwt.encode({"iss": ISS, "aud": ctl["aud"], "sub": "u1", "preferred_username": "pu", "nonce": ctl["nonce"],
                            "iat": now, "exp": now + 300}, rsa_key, algorithm="RS256", headers={"kid": ctl["kid"]})
            return httpx.Response(200, json={"id_token": t})
        return httpx.Response(404)

    oidc_login.discovery.cache_clear()
    monkeypatch.setattr(oidc_login, "_http_client", httpx.Client(transport=httpx.MockTransport(handler)))
    client.cookies.clear()
    yield ctl
    oidc_login.discovery.cache_clear()
    client.cookies.clear()


def begin(client, ctl):
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    ctl["nonce"] = q["nonce"][0]
    return q["state"][0]


def cb(client, state, code="c"):
    return client.get(f"/api/auth/oidc/callback?code={code}&state={state}", follow_redirects=False)


def test_oidc_public_client_round_trip(client, oidc):
    s = begin(client, oidc)
    r = cb(client, s)
    assert r.status_code == 302 and r.headers["location"] == "/"
    assert "client_secret" not in oidc["forms"][0] and oidc["forms"][0]["code_verifier"]
    assert client.get("/api/auth/me").json()["user"] == "pu"


def test_oidc_callback_errors(client, oidc):
    r = client.get("/api/auth/oidc/callback?error=access_denied&error_description=user+cancelled")
    assert r.status_code == 401 and "access_denied user cancelled" in r.json()["detail"]
    assert cb(client, "x").status_code == 400 and "expired" in cb(client, "x").json()["detail"]   # no flow cookie
    s = begin(client, oidc)
    oidc["token"] = 400
    r = cb(client, s)
    assert r.status_code == 401 and "token exchange failed: invalid_grant" in r.json()["detail"]
    oidc["token"], oidc["id_token"] = 200, False
    assert "no id_token" in cb(client, s).json()["detail"]
    oidc["id_token"], oidc["aud"] = True, "someone-else"
    r = cb(client, s)
    assert r.status_code == 401 and r.json()["detail"].startswith("invalid id_token:")
    oidc["aud"] = "gb"
    nonce = oidc["nonce"]
    oidc["nonce"] = "forged"
    assert cb(client, s).json()["detail"] == "nonce mismatch"
    oidc["nonce"], oidc["kid"] = nonce, "rotated"
    r = cb(client, s)
    assert r.status_code == 401 and r.json()["detail"] == "id_token signing key not found"
    oidc["kid"], oidc["keys"] = "k1", 500
    r = cb(client, s)
    assert r.status_code == 503 and "keys unavailable: HTTPStatusError" in r.json()["detail"]


def test_oidc_login_not_configured_and_discovery_outage(client, oidc, monkeypatch):
    monkeypatch.setattr(get_settings(), "oidc_client_id", "")
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 400 and "SSO is not configured" in r.json()["detail"]
    monkeypatch.setattr(get_settings(), "oidc_client_id", "gb")
    oidc["disc"] = 503
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 503 and "identity provider unavailable: HTTPStatusError" in r.json()["detail"]
    oidc["disc"] = 200
    assert oidc_login.discovery(ISS)["issuer"] == ISS
    oidc["disc"] = 500
    monkeypatch.setattr(oidc_login, "DISCOVERY_TTL_S", -1)                 # expired, IdP down: last good copy used
    assert oidc_login.discovery(ISS)["token_endpoint"] == ISS + "/token"


def test_public_base_and_cookie_flags(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "public_url", "")
    r = req({"x-forwarded-host": "gb.contoso.com, proxy", "x-forwarded-proto": "https"})
    assert oidc_login.public_base(r) == "https://gb.contoso.com" and oidc_login._cookie_secure(r)
    assert oidc_login.public_base(req()) == "http://testserver" and not oidc_login._cookie_secure(req())
    monkeypatch.setattr(st, "public_url", "https://gb.example.com/")
    assert oidc_login.public_base(req()) == "https://gb.example.com" and oidc_login._cookie_secure(req())
    monkeypatch.setattr(st, "oidc_redirect_url", "https://gb/cb")
    assert oidc_login.redirect_uri(req()) == "https://gb/cb"


# ── saml_login.py ───────────────────────────────────────────────────────────

@pytest.fixture
def saml_cfg(monkeypatch):
    st = get_settings()
    for k, v in {"auth_mode": "saml", "saml_idp_metadata": METADATA, "oidc_role_map": {"PLM-Admins": "admin"},
                 "oidc_default_role": "", "oidc_issuer": "", "secret_key": "x" * 40, "saml_idp_entity_id": "",
                 "saml_role_attribute": "", "saml_allow_idp_initiated": False, "public_url": ""}.items():
        monkeypatch.setattr(st, k, v)
    saml_login.idp_metadata.cache_clear()
    yield st
    saml_login.idp_metadata.cache_clear()


def build(aid="_a1", rid="_r", *, issuer=IDP, conditions=True, noa=True, nb=True, subject=True, method="bearer",
          recipient=ACS, attrs=None, name="asha@contoso.com"):
    cond = ""
    if conditions:
        cond = (f'<saml:Conditions {"NotBefore=" + chr(34) + ts(-60) + chr(34) if nb else ""} '
                f'{"NotOnOrAfter=" + chr(34) + ts(300) + chr(34) if noa else ""}><saml:AudienceRestriction>'
                f'<saml:Audience>{SP}</saml:Audience></saml:AudienceRestriction></saml:Conditions>')
    irt = f'InResponseTo="{rid}" ' if rid else ""
    subj = (f'<saml:Subject><saml:NameID>{name}</saml:NameID><saml:SubjectConfirmation '
            f'Method="urn:oasis:names:tc:SAML:2.0:cm:{method}"><saml:SubjectConfirmationData {irt}'
            f'Recipient="{recipient}" NotOnOrAfter="{ts(300)}"/></saml:SubjectConfirmation></saml:Subject>') if subject else ""
    at = "".join(f'<saml:Attribute Name="{k}">' + "".join(f"<saml:AttributeValue>{x}</saml:AttributeValue>" for x in v)
                 + "</saml:Attribute>" for k, v in (attrs or {"groups": ["PLM-Admins"]}).items())
    return etree.fromstring(f'<saml:Assertion xmlns:saml="{SAML}" ID="{aid}" Version="2.0" IssueInstant="{ts()}">'
                            f'<saml:Issuer>{issuer}</saml:Issuer>{subj}{cond}<saml:AttributeStatement>{at}'
                            f'</saml:AttributeStatement></saml:Assertion>')


def verify(b64, rid="_r"):
    return saml_login.verify_response(b64, certs=[CERT_B64], idp_entity_id=IDP, sp_entity=SP, acs=ACS, request_id=rid)


def raw_response(inner="", status="urn:oasis:names:tc:SAML:2.0:status:Success", tag="samlp:Response"):
    st = f'<samlp:Status><samlp:StatusCode Value="{status}"/></samlp:Status>' if status else ""
    return base64.b64encode(f'<{tag} xmlns:samlp="{SAMLP}" xmlns:saml="{SAML}" ID="_r1">{st}{inner}</{tag}>'.encode()).decode()


def test_saml_verify_structural_errors(saml_cfg):
    cases = [
        ("!!!notbase64", "malformed SAMLResponse"),
        (base64.b64encode(b'<!DOCTYPE x [<!ENTITY a "b">]><x/>').decode(), "malformed SAMLResponse"),
        (raw_response(tag="samlp:AuthnRequest"), "not a SAML Response"),
        (raw_response(status="urn:oasis:names:tc:SAML:2.0:status:Requester"), "IdP returned status urn:oasis:names:tc:SAML:2.0:status:Requester"),
        (raw_response(status=""), "IdP returned status unknown"),
        (raw_response("<saml:EncryptedAssertion/>"), "encrypted assertions are not supported"),
        (raw_response(etree.tostring(build()).decode()), "neither the assertion nor the response is signed"),
    ]
    for b64, msg in cases:
        with pytest.raises(saml_login.SAMLError, match=msg.replace("(", r"\(")):
            verify(b64)
    with pytest.raises(saml_login.SAMLError, match="DTDs"):
        saml_login._parse(b"<!DOCTYPE foo><foo/>")


@pytest.mark.parametrize("kw,msg", [
    ({"issuer": "https://other-idp"}, "issuer is not the configured IdP"),
    ({"conditions": False}, "no Conditions"),
    ({"noa": False}, "no NotOnOrAfter"),
    ({"subject": False}, "no subject"),
    ({"method": "holder-of-key"}, "no valid bearer subject confirmation"),
    ({"recipient": "https://evil/acs"}, "no valid bearer subject confirmation"),
])
def test_saml_verify_assertion_errors(saml_cfg, kw, msg):
    with pytest.raises(saml_login.SAMLError, match=msg):
        verify(response(sign(build(**kw))))


def test_saml_verify_response_level_signature_and_unsolicited(saml_cfg):
    resp = etree.fromstring(base64.b64decode(raw_response(etree.tostring(build(nb=False, rid="")).decode())))
    signed = sign(resp)
    b64 = base64.b64encode(etree.tostring(signed)).decode()
    out = verify(b64, rid=None)                                     # IdP-initiated, whole Response signed
    assert out["name_id"] == "asha@contoso.com" and out["attributes"] == {"groups": ["PLM-Admins"]}
    with pytest.raises(saml_login.SAMLError, match="subject confirmation"):
        verify(response(sign(build(rid="_some-request"))), rid=None)  # unsolicited, yet answers some request


def test_saml_metadata_sources(saml_cfg, tmp_path, monkeypatch):
    p = tmp_path / "idp.xml"
    p.write_text(METADATA)
    assert saml_login._load_metadata(str(p))["entity_id"] == IDP
    calls = []

    def fake_get(url, timeout):
        calls.append(url)
        if "down" in url:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, content=METADATA.encode(), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    assert saml_login._load_metadata("http://localhost:8080/md")["sso_url"] == IDP + "/sso"
    with pytest.raises(saml_login.SAMLError, match="cannot fetch IdP metadata: ConnectError"):
        saml_login._load_metadata("https://down.example.com/md")
    # cached URL metadata survives an outage once the TTL is over
    url = "https://idp.example.com/md"
    assert saml_login.idp_metadata(url)["entity_id"] == IDP
    assert saml_login.idp_metadata(url) and calls.count(url) == 1
    monkeypatch.setattr(saml_cfg, "saml_metadata_ttl_s", -1)
    monkeypatch.setattr(saml_login, "_load_metadata", lambda s: (_ for _ in ()).throw(OSError("down")))
    assert saml_login.idp_metadata(url)["entity_id"] == IDP
    with pytest.raises(OSError):
        saml_login.idp_metadata("https://never-seen.example.com/md")


def ed(entity, sso=True, cert=True):
    s = '<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="https://x/sso"/>'
    c = (f'<md:KeyDescriptor><ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:X509Data><ds:X509Certificate>'
         f'{CERT_B64}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>')
    return (f'<md:EntityDescriptor entityID="{entity}"><md:IDPSSODescriptor protocolSupportEnumeration="x">'
            f'{c if cert else ""}{s if sso else ""}</md:IDPSSODescriptor></md:EntityDescriptor>')


def fed(*eds):
    return f'<md:EntitiesDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata">{"".join(eds)}</md:EntitiesDescriptor>'


def test_saml_federation_metadata(saml_cfg, monkeypatch):
    with pytest.raises(saml_login.SAMLError, match="several IdPs"):
        saml_login._load_metadata(fed(ed("a"), ed("b")))
    monkeypatch.setattr(saml_cfg, "saml_idp_entity_id", "b")
    assert saml_login._load_metadata(fed(ed("a"), ed("b")))["entity_id"] == "b"
    with pytest.raises(saml_login.SAMLError, match="no IdP entity 'b'"):
        saml_login._load_metadata(fed(ed("a")))
    monkeypatch.setattr(saml_cfg, "saml_idp_entity_id", "")
    with pytest.raises(saml_login.SAMLError, match="no IdP entity$"):
        saml_login._load_metadata(fed())
    with pytest.raises(saml_login.SAMLError, match="needs an HTTP-Redirect"):
        saml_login._load_metadata(fed(ed("a", sso=False)))
    with pytest.raises(saml_login.SAMLError, match="needs an HTTP-Redirect"):
        saml_login._load_metadata(fed(ed("a", cert=False)))


def test_saml_endpoints_config_errors(client, saml_cfg, monkeypatch):
    monkeypatch.setattr(saml_cfg, "saml_idp_metadata", "")
    r = client.get("/api/auth/saml/login", follow_redirects=False)
    assert r.status_code == 400 and "SAML is not configured" in r.json()["detail"]
    monkeypatch.setattr(saml_cfg, "saml_idp_metadata", "<broken")
    r = client.get("/api/auth/saml/login", follow_redirects=False)
    assert r.status_code == 503 and r.json()["detail"].startswith("cannot read IdP metadata")
    monkeypatch.setattr(saml_cfg, "auth_mode", "oidc")
    assert client.get("/api/auth/saml/login", follow_redirects=False).status_code == 400
    r = client.post("/api/auth/saml/acs", data={"SAMLResponse": "x"})
    assert r.status_code == 400 and r.json()["detail"] == "SAML sign-in is not enabled"
    monkeypatch.setattr(saml_cfg, "auth_mode", "saml")
    r = client.post("/api/auth/saml/acs", data={"SAMLResponse": "x"})
    assert r.status_code == 400 and "IdP-initiated sign-in is disabled" in r.json()["detail"]


def test_saml_idp_initiated_long_id_and_custom_role_attr(client, saml_cfg, monkeypatch):
    monkeypatch.setattr(saml_cfg, "saml_allow_idp_initiated", True)
    monkeypatch.setattr(saml_cfg, "saml_role_attribute", "Department")
    aid = "_" + "a" * 220
    a = build(aid, rid="", attrs={"department": ["PLM-Admins"], "mail": ["boss@contoso.com"]})
    r = client.post("/api/auth/saml/acs", data={"SAMLResponse": response(sign(a))}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/api/auth/me").json() == {"user": "boss@contoso.com", "roles": ["admin"], "mode": "saml"}
    r = client.post("/api/auth/saml/acs", data={"SAMLResponse": response(sign(a))}, follow_redirects=False)
    assert r.status_code == 401 and "already used" in r.json()["detail"]          # hashed long id still replay-checked
    client.cookies.clear()


def test_saml_sso_url_with_query_and_custom_entity(client, saml_cfg, monkeypatch):
    monkeypatch.setattr(saml_cfg, "saml_idp_metadata", METADATA.replace(f'Location="{IDP}/sso"', f'Location="{IDP}/sso?tenant=1"'))
    monkeypatch.setattr(saml_cfg, "saml_sp_entity_id", "urn:gb:sp")
    r = client.get("/api/auth/saml/login?next=//evil", follow_redirects=False)
    loc = r.headers["location"]
    assert loc.startswith(IDP + "/sso?tenant=1&SAMLRequest=")
    relay = parse_qs(urlparse(loc).query)["RelayState"][0]
    assert jwt.decode(relay, "x" * 40, algorithms=["HS256"])["next"] == "/"
    assert 'entityID="urn:gb:sp"' in client.get("/api/auth/saml/metadata").text


def test_saml_round_trip_through_helpers(client, saml_cfg):
    rid, relay = start(client)
    assert saml_post(client, response(sign(build("_z1", rid))), relay).status_code == 303
    client.cookies.clear()
