"""Authentication (OIDC JWT / SSO session from OIDC or SAML, e.g. Entra ID, Okta, ADFS, Cognito) and role-based authorization.

Roles (hierarchical): viewer < reviewer < editor < admin
  viewer   — read graph, ontology, chat
  reviewer — approve/reject candidates
  editor   — upload documents, edit ontology
  admin    — workspaces, deletes, audit
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass, field
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException, Request

from .config import get_settings

LEVEL = {"viewer": 0, "reviewer": 1, "editor": 2, "admin": 3}


@dataclass
class Principal:
    sub: str
    roles: list[str] = field(default_factory=list)

    @property
    def level(self) -> int:
        return max([LEVEL.get(r, -1) for r in self.roles] or [-1])


@lru_cache
def _jwks() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(get_settings().oidc_jwks_url, cache_keys=True, lifespan=3600)


SESSION_COOKIE = "gb_session"
DEFAULT_SECRET = "change-me-in-production-use-a-long-random-value"


def hash_password(password: str, iterations: int = 240_000, salt: str | None = None) -> str:
    """pbkdf2 hash for GB_LOCAL_USERS: python -c "from graphbuilder.auth import hash_password as h; print(h('pw'))" """
    import secrets

    salt = salt or secrets.token_hex(8)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
    return f"pbkdf2${iterations}${salt}${dk}"


def _check_password(stored: str, given: str) -> bool:
    if stored.startswith("pbkdf2$"):
        try:
            _, it, salt, _dk = stored.split("$", 3)
            return hmac.compare_digest(hash_password(given, int(it), salt), stored)
        except ValueError:
            return False
    return hmac.compare_digest(stored.encode(), given.encode())


def local_users() -> dict[str, tuple[str, str]]:
    """username -> (password-or-hash, role). pbkdf2 hashes contain '$' but no ':'."""
    out: dict[str, tuple[str, str]] = {}
    for entry in get_settings().local_users.split(","):
        parts = entry.strip().split(":")
        if len(parts) >= 2 and parts[0]:
            out[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "viewer")
    return out


def authenticate(username: str, password: str) -> Principal | None:
    u = local_users().get(username)
    if u and _check_password(u[0], password):
        return Principal(sub=username, roles=[u[1]])
    _check_password("pbkdf2$1000$x$0", password)  # similar work for unknown users (timing)
    return None


def _secret() -> str:
    s = get_settings()
    if s.env == "prod" and s.secret_key == DEFAULT_SECRET:
        raise HTTPException(500, "set GB_SECRET_KEY in production")
    return s.secret_key


def issue_session(p: Principal) -> str:
    now = int(time.time())
    return jwt.encode({"sub": p.sub, "roles": p.roles, "iat": now,
                       "exp": now + get_settings().session_hours * 3600, "iss": "graphbuilder"},
                      _secret(), algorithm="HS256")


def _local_principal(request: Request) -> Principal:
    header = request.headers.get("authorization", "")
    token = header.split(" ", 1)[1] if header.lower().startswith("bearer ") else request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(401, "not signed in")
    try:
        claims = jwt.decode(token, _secret(), algorithms=["HS256"], issuer="graphbuilder")
    except jwt.PyJWTError as e:
        raise HTTPException(401, "session expired or invalid") from e
    return Principal(sub=claims["sub"], roles=list(claims.get("roles") or []))


def get_principal(request: Request) -> Principal:
    s = get_settings()
    if s.auth_mode == "none":
        if s.env == "prod":
            raise HTTPException(500, "auth_mode=none is not allowed in prod")
        return Principal(sub=request.headers.get("x-dev-user", "dev-user"), roles=["admin"])
    if s.auth_mode == "local":
        return _local_principal(request)
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer ") or (s.auth_mode == "saml" and not s.oidc_issuer):
        if request.cookies.get(SESSION_COOKIE):   # browser signed in through SSO (OIDC or SAML)
            return _local_principal(request)
        raise HTTPException(401, "not signed in", headers={"WWW-Authenticate": "Bearer"})
    token = header.split(" ", 1)[1]
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token, key, algorithms=["RS256", "ES256"],
            audience=s.oidc_audience or None, issuer=s.oidc_issuer or None,
            options={"verify_aud": bool(s.oidc_audience)},
        )
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid token: {e}") from e
    roles = claims.get(s.oidc_roles_claim) or claims.get("roles") or []
    if isinstance(roles, str):
        roles = [roles]
    roles = [r.lower().removeprefix("graphbuilder-") for r in roles]
    return Principal(sub=str(claims.get("email") or claims.get("username") or claims["sub"]), roles=roles)


def require(role: str):
    need = LEVEL[role]

    def dep(p: Principal = Depends(get_principal)) -> Principal:
        if p.level < need:
            raise HTTPException(403, f"requires role '{role}'")
        return p

    return dep
