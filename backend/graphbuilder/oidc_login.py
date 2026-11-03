"""Browser single sign-on: OpenID Connect authorization-code flow with PKCE.

Works with Microsoft Entra ID, Okta, Ping, ADFS 2016+, Amazon Cognito, Keycloak, Google Workspace … For identity
providers that only speak SAML, federate them into Entra ID or Cognito (both accept SAML IdPs) and point GraphBuilder
at that OIDC issuer; see docs/deploy/sso.md.

Flow: /api/auth/oidc/login -> IdP sign-in -> /api/auth/oidc/callback (code + PKCE verifier exchanged server-side,
id_token signature / issuer / audience / nonce verified) -> GraphBuilder session cookie (httpOnly) -> back to the app.
API clients (e.g. a chatbot backend) keep using IdP access tokens as `Authorization: Bearer`.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import auth as auth_mod
from .config import get_settings

router = APIRouter(prefix="/api/auth/oidc", tags=["auth"])
FLOW_COOKIE = "gb_oidc_flow"
_http_client: httpx.Client | None = None      # tests inject a mock transport


def _http() -> httpx.Client:
    return _http_client or httpx.Client(timeout=20)


_DISCOVERY: dict[str, tuple[float, dict[str, Any]]] = {}
DISCOVERY_TTL_S = 3600


def discovery(issuer: str) -> dict[str, Any]:
    """OpenID configuration, cached for an hour; the last good copy is used if the IdP is briefly unreachable."""
    hit = _DISCOVERY.get(issuer)
    if hit and time.time() - hit[0] < DISCOVERY_TTL_S:
        return hit[1]
    try:
        r = _http().get(issuer.rstrip("/") + "/.well-known/openid-configuration")
        r.raise_for_status()
        doc = r.json()
    except (httpx.HTTPError, ValueError) as e:
        if hit:
            return hit[1]
        raise HTTPException(503, f"identity provider unavailable: {type(e).__name__}") from e
    _DISCOVERY[issuer] = (time.time(), doc)
    return doc


discovery.cache_clear = _DISCOVERY.clear      # same call as the old lru_cache, used by tests


def _jwk_for(token: str, jwks_uri: str):
    kid = jwt.get_unverified_header(token).get("kid")
    try:
        r = _http().get(jwks_uri)
        r.raise_for_status()
        keys = r.json().get("keys", [])
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(503, f"identity provider keys unavailable: {type(e).__name__}") from e
    for k in keys:
        if kid is None or k.get("kid") == kid:
            return jwt.PyJWK(k).key
    raise HTTPException(401, "id_token signing key not found")


def public_base(request: Request) -> str:
    st = get_settings()
    if st.public_url:
        return st.public_url.rstrip("/")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{proto}://{host.split(',')[0].strip()}"


def redirect_uri(request: Request) -> str:
    return get_settings().oidc_redirect_url or public_base(request) + "/api/auth/oidc/callback"


def roles_from_claims(claims: dict[str, Any]) -> list[str]:
    """App roles / groups -> GraphBuilder roles. GB_OIDC_ROLE_MAP maps group ids or names to roles."""
    st = get_settings()
    raw = claims.get(st.oidc_roles_claim) or claims.get("roles") or claims.get("groups") or []
    if isinstance(raw, str):        # SAML-federated attributes often arrive as one string: "[a, b]" or "a,b"
        raw = [x for x in re.split(r"[,\s]+", raw.strip("[] ")) if x]
    roles = set()
    passthrough = (not st.oidc_role_map) if st.oidc_role_passthrough is None else st.oidc_role_passthrough
    for r in raw:
        mapped = st.oidc_role_map.get(str(r)) or (str(r).lower().removeprefix("graphbuilder-") if passthrough else "")
        if mapped in auth_mod.LEVEL:
            roles.add(mapped)
    if not roles and st.oidc_default_role in auth_mod.LEVEL:
        roles.add(st.oidc_default_role)
    return sorted(roles, key=lambda x: auth_mod.LEVEL[x])


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _cookie_secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https" or \
        get_settings().public_url.startswith("https://")


@router.get("/login")
def login(request: Request, next: str = "/"):
    st = get_settings()
    if st.auth_mode != "oidc" or not (st.oidc_issuer and st.oidc_client_id):
        raise HTTPException(400, "SSO is not configured (GB_AUTH_MODE=oidc, GB_OIDC_ISSUER, GB_OIDC_CLIENT_ID)")
    meta = discovery(st.oidc_issuer)
    verifier, state, nonce = _b64(secrets.token_bytes(32)), _b64(secrets.token_bytes(16)), _b64(secrets.token_bytes(16))
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    params = {"response_type": "code", "client_id": st.oidc_client_id, "redirect_uri": redirect_uri(request),
              "scope": st.oidc_scopes, "state": state, "nonce": nonce, "code_challenge": challenge,
              "code_challenge_method": "S256"}
    safe_next = next if next.startswith("/") and not next.startswith(("//", "/\\")) else "/"
    flow = jwt.encode({"v": verifier, "s": state, "n": nonce, "next": safe_next, "exp": int(time.time()) + 600},
                      auth_mod._secret(), algorithm="HS256")
    resp = RedirectResponse(meta["authorization_endpoint"] + "?" + urlencode(params), status_code=302)
    resp.set_cookie(FLOW_COOKIE, flow, httponly=True, samesite="lax", secure=_cookie_secure(request), max_age=600,
                    path="/api/auth/oidc")
    return resp


@router.get("/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    from .db import audit, session_scope

    st = get_settings()
    if error:
        raise HTTPException(401, f"sign-in failed at the identity provider: {error} {error_description}"[:300])
    try:
        flow = jwt.decode(request.cookies.get(FLOW_COOKIE, ""), auth_mod._secret(), algorithms=["HS256"])
    except jwt.PyJWTError as e:
        raise HTTPException(400, "sign-in session expired; start again") from e
    if not state or not secrets.compare_digest(state, flow["s"]):
        raise HTTPException(400, "state mismatch")
    meta = discovery(st.oidc_issuer)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(request),
            "client_id": st.oidc_client_id, "code_verifier": flow["v"]}
    if st.oidc_client_secret:
        data["client_secret"] = st.oidc_client_secret
    r = _http().post(meta["token_endpoint"], data=data, headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise HTTPException(401, f"token exchange failed: {r.text[:200]}")
    id_token = r.json().get("id_token")
    if not id_token:
        raise HTTPException(401, "identity provider returned no id_token (is the 'openid' scope allowed?)")
    try:
        claims = jwt.decode(id_token, _jwk_for(id_token, meta["jwks_uri"]), algorithms=["RS256", "ES256", "PS256"],
                            audience=st.oidc_client_id, issuer=meta.get("issuer", st.oidc_issuer), leeway=60)
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid id_token: {e}") from e
    if claims.get("nonce") != flow["n"]:
        raise HTTPException(401, "nonce mismatch")
    user = str(claims.get("email") or claims.get("preferred_username") or claims.get("upn") or claims["sub"])
    roles = roles_from_claims(claims)
    if not roles:
        with session_scope() as s:
            audit(s, "", user, "auth.sso_denied", "user", user[:64])
        raise HTTPException(403, "signed in, but you have no GraphBuilder role; ask an admin to assign one")
    p = auth_mod.Principal(sub=user, roles=roles)
    resp = RedirectResponse(flow.get("next") or "/", status_code=302)
    resp.set_cookie(auth_mod.SESSION_COOKIE, auth_mod.issue_session(p), httponly=True, samesite="lax",
                    secure=_cookie_secure(request), max_age=st.session_hours * 3600, path="/")
    resp.delete_cookie(FLOW_COOKIE, path="/api/auth/oidc")
    with session_scope() as s:
        audit(s, "", user, "auth.sso_login", "user", user[:64], roles=roles)
    return resp
