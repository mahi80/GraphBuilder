"""Authentication (OIDC JWT, e.g. Amazon Cognito / Entra ID) and role-based authorization.

Roles (hierarchical): viewer < reviewer < editor < admin
  viewer   — read graph, ontology, chat
  reviewer — approve/reject candidates
  editor   — upload documents, edit ontology
  admin    — workspaces, deletes, audit
"""

from __future__ import annotations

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


def get_principal(request: Request) -> Principal:
    s = get_settings()
    if s.auth_mode == "none":
        if s.env == "prod":
            raise HTTPException(500, "auth_mode=none is not allowed in prod")
        return Principal(sub=request.headers.get("x-dev-user", "dev-user"), roles=["admin"])
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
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
