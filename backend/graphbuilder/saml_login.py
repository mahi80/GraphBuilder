"""Native SAML 2.0 single sign-on (service provider), for identity providers that only offer SAML.

Flow (SP-initiated): /api/auth/saml/login -> AuthnRequest (HTTP-Redirect) -> IdP sign-in -> IdP POSTs the
SAMLResponse to /api/auth/saml/acs -> verified -> GraphBuilder session cookie -> back to the app.
IdP admins can import /api/auth/saml/metadata (entity ID + ACS URL).

What is verified before anyone is signed in:
* the XML signature (RSA/ECDSA with SHA-256 or stronger; SHA-1 is rejected) against the IdP certificate from its
  metadata, and only the *signed* assertion is read (exactly one assertion allowed: blocks signature wrapping);
* Issuer = IdP entity ID; Audience = our entity ID; Recipient / Destination = our ACS URL;
* NotBefore / NotOnOrAfter (2 minutes clock skew); InResponseTo = the request we sent (carried in a signed,
  short-lived RelayState, so no cross-site cookie is needed);
* the assertion ID was never used before (replay protection, shared across API replicas via the database).
Encrypted assertions are not supported: turn assertion encryption off for this app (the HTTPS channel protects it).
"""

from __future__ import annotations

import base64
import datetime as dt
import secrets
import time
import zlib
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape

import jwt
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from lxml import etree

from . import auth as auth_mod
from .config import get_settings

router = APIRouter(prefix="/api/auth/saml", tags=["auth"])
NS = {"samlp": "urn:oasis:names:tc:SAML:2.0:protocol", "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
      "md": "urn:oasis:names:tc:SAML:2.0:metadata", "ds": "http://www.w3.org/2000/09/xmldsig#"}
SKEW = 120
EMAIL_ATTRS = ["email", "mail", "emailaddress", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
               "urn:oid:0.9.2342.19200300.100.1.3", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"]
GROUP_ATTRS = ["groups", "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups",
               "http://schemas.microsoft.com/ws/2008/06/identity/claims/role", "role", "roles", "memberOf"]
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True)


class SAMLError(Exception):
    pass


def _parse(xml: bytes) -> etree._Element:
    if b"<!DOCTYPE" in xml[:2000].upper():
        raise SAMLError("DTDs are not allowed")
    return etree.fromstring(xml, parser=_PARSER)


def _base(request: Request) -> str:
    from .oidc_login import public_base

    return public_base(request)


def sp_entity_id(request: Request) -> str:
    return get_settings().saml_sp_entity_id or _base(request) + "/api/auth/saml/metadata"


def acs_url(request: Request) -> str:
    return _base(request) + "/api/auth/saml/acs"


_META: dict[str, tuple[float, dict[str, Any]]] = {}


def _local(url: str) -> bool:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "") in ("localhost", "127.0.0.1", "::1")


def idp_metadata(source: str) -> dict[str, Any]:
    """IdP entity ID, SSO URL and signing certificates from a metadata URL, file path or XML.

    URL metadata is cached for GB_SAML_METADATA_TTL_S (certificate rollover without a restart); if a refresh fails
    the last good copy is kept. Plain http is refused (except localhost): the certificates in it are the trust anchor."""
    hit = _META.get(source)
    ttl = get_settings().saml_metadata_ttl_s
    if hit and (not source.startswith(("https://", "http://")) or time.time() - hit[0] < ttl):
        return hit[1]
    try:
        data = _load_metadata(source)
    except (SAMLError, OSError, etree.XMLSyntaxError):
        if hit:
            return hit[1]
        raise
    _META[source] = (time.time(), data)
    return data


idp_metadata.cache_clear = _META.clear          # tests


def _load_metadata(source: str) -> dict[str, Any]:
    if source.lstrip().startswith("<"):
        xml = source.encode()
    elif source.startswith(("https://", "http://")):
        import httpx

        if source.startswith("http://") and not _local(source):
            raise SAMLError("IdP metadata must be fetched over https")
        try:
            r = httpx.get(source, timeout=20)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise SAMLError(f"cannot fetch IdP metadata: {type(e).__name__}") from e
        xml = r.content
    else:
        with open(source, "rb") as fh:
            xml = fh.read()
    root = _parse(xml)
    want = get_settings().saml_idp_entity_id
    eds = [root] if root.tag == f"{{{NS['md']}}}EntityDescriptor" else root.findall(".//md:EntityDescriptor", NS)
    eds = [e for e in eds if e.find("md:IDPSSODescriptor", NS) is not None]
    if want:
        eds = [e for e in eds if e.get("entityID") == want]
    if not eds:
        raise SAMLError("metadata has no IdP entity" + (f" '{want}'" if want else ""))
    if len(eds) > 1:
        raise SAMLError("metadata lists several IdPs: set GB_SAML_IDP_ENTITY_ID")
    ed = eds[0]
    idp = ed.find("md:IDPSSODescriptor", NS)
    if idp is None:
        raise SAMLError("metadata has no IDPSSODescriptor")
    sso = next((e.get("Location") for e in idp.findall("md:SingleSignOnService", NS)
                if e.get("Binding", "").endswith("HTTP-Redirect")), None)
    certs = [c.text.strip() for kd in idp.findall("md:KeyDescriptor", NS) if kd.get("use") in (None, "signing")
             for c in kd.findall(".//ds:X509Certificate", NS) if c.text]
    if not (sso and certs):
        raise SAMLError("metadata needs an HTTP-Redirect SingleSignOnService and a signing certificate")
    return {"entity_id": ed.get("entityID"), "sso_url": sso, "certs": certs}


def _meta() -> dict[str, Any]:
    st = get_settings()
    src = st.saml_idp_metadata
    if not src:
        raise HTTPException(400, "SAML is not configured (GB_SAML_IDP_METADATA = metadata URL, file or XML)")
    try:
        return idp_metadata(src)
    except (SAMLError, OSError, etree.XMLSyntaxError) as e:
        raise HTTPException(503, f"cannot read IdP metadata: {e}") from e


@router.get("/metadata")
def metadata(request: Request):
    """Service-provider metadata to give your IdP admin."""
    xml = (f'<?xml version="1.0"?><md:EntityDescriptor xmlns:md="{NS["md"]}" entityID="{escape(sp_entity_id(request))}">'
           f'<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" '
           f'protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
           f'<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>'
           f'<md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
           f'Location="{escape(acs_url(request))}" index="0" isDefault="true"/></md:SPSSODescriptor></md:EntityDescriptor>')
    return Response(xml, media_type="application/samlmetadata+xml")


@router.get("/login")
def login(request: Request, next: str = "/"):
    st = get_settings()
    if st.auth_mode != "saml":
        raise HTTPException(400, "SAML sign-in is not enabled (GB_AUTH_MODE=saml)")
    meta = _meta()
    req_id = "_" + secrets.token_hex(16)
    now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    authn = (f'<samlp:AuthnRequest xmlns:samlp="{NS["samlp"]}" xmlns:saml="{NS["saml"]}" ID="{req_id}" Version="2.0" '
             f'IssueInstant="{now}" Destination="{escape(meta["sso_url"])}" '
             f'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
             f'AssertionConsumerServiceURL="{escape(acs_url(request))}">'
             f'<saml:Issuer>{escape(sp_entity_id(request))}</saml:Issuer>'
             f'<samlp:NameIDPolicy AllowCreate="true"/></samlp:AuthnRequest>')
    deflater = zlib.compressobj(9, zlib.DEFLATED, -15)
    encoded = base64.b64encode(deflater.compress(authn.encode()) + deflater.flush()).decode()
    safe_next = next if next.startswith("/") and not next.startswith(("//", "/\\")) else "/"
    relay = jwt.encode({"rid": req_id, "next": safe_next, "exp": int(time.time()) + 900}, auth_mod._secret(),
                       algorithm="HS256")
    sep = "&" if "?" in meta["sso_url"] else "?"
    return RedirectResponse(meta["sso_url"] + sep + urlencode({"SAMLRequest": encoded, "RelayState": relay}), 302)


def _time(v: str | None) -> float | None:
    if not v:
        return None
    return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()


def verify_response(saml_response_b64: str, *, certs: list[str], idp_entity_id: str, sp_entity: str, acs: str,
                    request_id: str | None, now: float | None = None) -> dict[str, Any]:
    """Verify a base64 SAMLResponse; returns {"name_id", "attributes", "assertion_id", "not_on_or_after"}."""
    from signxml import XMLVerifier

    now = now or time.time()
    try:
        raw = base64.b64decode(saml_response_b64)
        root = _parse(raw)
    except Exception as e:
        raise SAMLError("malformed SAMLResponse") from e
    if root.tag != f"{{{NS['samlp']}}}Response":
        raise SAMLError("not a SAML Response")
    status = root.find("samlp:Status/samlp:StatusCode", NS)
    if status is None or not status.get("Value", "").endswith(":Success"):
        raise SAMLError(f"IdP returned status {status.get('Value') if status is not None else 'unknown'}")
    if root.find(".//saml:EncryptedAssertion", NS) is not None:
        raise SAMLError("encrypted assertions are not supported; disable assertion encryption for this app")
    assertions = root.findall(".//saml:Assertion", NS)
    if len(assertions) != 1:
        raise SAMLError("expected exactly one assertion")
    if root.get("Destination") and root.get("Destination") != acs:
        raise SAMLError("Destination does not match this service")
    signed: etree._Element | None = None
    last_err: Exception | None = None
    targets = [etree.tostring(assertions[0])] if assertions[0].find("ds:Signature", NS) is not None else []
    if root.find("ds:Signature", NS) is not None:
        targets.append(raw)
    if not targets:
        raise SAMLError("neither the assertion nor the response is signed")
    for target in targets:
        for cert in certs:
            try:
                res = XMLVerifier().verify(target, x509_cert=cert)
                el = res.signed_xml
                signed = el if el.tag == f"{{{NS['saml']}}}Assertion" else el.find(".//saml:Assertion", NS)
                break
            except Exception as e:  # wrong cert / bad signature
                last_err = e
        if signed is not None:
            break
    if signed is None:
        raise SAMLError(f"signature verification failed: {last_err}")
    a = signed                                            # from here on, only the verified XML is used
    issuer = (a.findtext("saml:Issuer", namespaces=NS) or "").strip()
    if issuer != idp_entity_id:
        raise SAMLError("assertion issuer is not the configured IdP")
    cond = a.find("saml:Conditions", NS)
    if cond is None:
        raise SAMLError("assertion has no Conditions (audience and validity are required)")
    nb, noa = _time(cond.get("NotBefore")), _time(cond.get("NotOnOrAfter"))
    if noa is None:
        raise SAMLError("assertion has no NotOnOrAfter")
    if (nb and now + SKEW < nb) or now - SKEW >= noa:
        raise SAMLError("assertion is outside its validity window")
    if noa - now > get_settings().saml_max_assertion_lifetime_s:
        raise SAMLError("assertion validity is too long")
    auds = [x.text.strip() for x in cond.findall("saml:AudienceRestriction/saml:Audience", NS) if x.text]
    if sp_entity not in auds:
        raise SAMLError("assertion is for a different audience")
    subj = a.find("saml:Subject", NS)
    if subj is None:
        raise SAMLError("assertion has no subject")
    ok_conf = False
    for sc in subj.findall("saml:SubjectConfirmation", NS):
        d = sc.find("saml:SubjectConfirmationData", NS)
        if d is None or sc.get("Method") != "urn:oasis:names:tc:SAML:2.0:cm:bearer":
            continue
        cnoa = _time(d.get("NotOnOrAfter"))
        if d.get("Recipient") != acs or cnoa is None or now - SKEW >= cnoa:
            continue
        if request_id and d.get("InResponseTo") != request_id:      # SP-initiated: must answer OUR request
            continue
        if not request_id and d.get("InResponseTo"):                # unsolicited, yet answers some request
            continue
        ok_conf = True
    if not ok_conf:
        raise SAMLError("no valid bearer subject confirmation for this service")
    attrs: dict[str, list[str]] = {}
    for at in a.findall("saml:AttributeStatement/saml:Attribute", NS):
        attrs.setdefault(at.get("Name", ""), []).extend(
            (v.text or "").strip() for v in at.findall("saml:AttributeValue", NS) if (v.text or "").strip())
    return {"name_id": (subj.findtext("saml:NameID", namespaces=NS) or "").strip(), "attributes": attrs,
            "assertion_id": a.get("ID", ""), "not_on_or_after": cond.get("NotOnOrAfter") if cond is not None else None}


def _claims(attrs: dict[str, list[str]]) -> dict[str, Any]:
    st = get_settings()
    lower = {k.lower(): v for k, v in attrs.items()}
    names = [st.saml_role_attribute] if st.saml_role_attribute else []
    groups: list[str] = []
    for n in [*names, *GROUP_ATTRS]:
        groups += lower.get(n.lower(), [])
    return {"groups": groups}


@router.post("/acs")
def acs(request: Request, SAMLResponse: str = Form(...), RelayState: str = Form("")):
    from .db import SamlReplay, audit, now, session_scope
    from .oidc_login import _cookie_secure, roles_from_claims

    st = get_settings()
    if st.auth_mode != "saml":
        raise HTTPException(400, "SAML sign-in is not enabled")
    rid, nxt = None, "/"
    if RelayState:
        try:
            rs = jwt.decode(RelayState, auth_mod._secret(), algorithms=["HS256"])
            rid, nxt = rs.get("rid"), rs.get("next") or "/"
        except jwt.PyJWTError as e:
            raise HTTPException(400, "sign-in session expired; start again") from e
    elif not st.saml_allow_idp_initiated:
        raise HTTPException(400, "IdP-initiated sign-in is disabled; start from GraphBuilder")
    meta = _meta()
    try:
        r = verify_response(SAMLResponse, certs=meta["certs"], idp_entity_id=meta["entity_id"],
                            sp_entity=sp_entity_id(request), acs=acs_url(request), request_id=rid)
    except SAMLError as e:
        reason = str(e)
        with session_scope() as s:
            audit(s, "", "saml", "auth.saml_rejected", "user", "", reason=reason[:300])
        if reason.startswith("signature verification failed"):   # verifier internals stay in the audit log
            reason = "signature verification failed"
        raise HTTPException(401, f"SAML sign-in rejected: {reason}") from e
    aid = r["assertion_id"]
    if len(aid) > 190:                                    # fits the replay key column on any database
        import hashlib

        aid = "sha256:" + hashlib.sha256(aid.encode()).hexdigest()
    with session_scope() as s:
        if not aid or s.get(SamlReplay, aid) is not None:
            raise HTTPException(401, "SAML sign-in rejected: assertion already used")
        s.add(SamlReplay(assertion_id=aid, used_at=now()))
        s.query(SamlReplay).filter(SamlReplay.used_at < now() - dt.timedelta(days=2)).delete()
    lower = {k.lower(): v for k, v in r["attributes"].items()}
    user = next((lower[a.lower()][0] for a in EMAIL_ATTRS if lower.get(a.lower())), None) or r["name_id"]
    roles = roles_from_claims(_claims(r["attributes"]))
    if not roles:
        with session_scope() as s:
            audit(s, "", user, "auth.sso_denied", "user", user[:64])
        raise HTTPException(403, "signed in, but you have no GraphBuilder role; ask an admin to assign one")
    p = auth_mod.Principal(sub=user, roles=roles)
    resp = RedirectResponse(nxt if nxt.startswith("/") and not nxt.startswith(("//", "/\\")) else "/", status_code=303)
    resp.set_cookie(auth_mod.SESSION_COOKIE, auth_mod.issue_session(p), httponly=True, samesite="lax",
                    secure=_cookie_secure(request), max_age=st.session_hours * 3600, path="/")
    with session_scope() as s:
        audit(s, "", user, "auth.saml_login", "user", user[:64], roles=roles)
    return resp
