"""Native SAML 2.0 SP: real XML signatures from a test IdP, plus the attacks the verifier must stop."""

import base64
import datetime as dt
import zlib
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree
from signxml import XMLSigner

from graphbuilder import saml_login
from graphbuilder.config import get_settings

IDP = "https://idp.contoso.com/saml"
SAML = "urn:oasis:names:tc:SAML:2.0:assertion"


def make_cert(cn="idp"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    return key, cert


KEY, CERT = make_cert()
CERT_PEM = CERT.public_bytes(serialization.Encoding.PEM)
CERT_B64 = b"".join(CERT_PEM.split(b"\n")[1:-2]).decode()
METADATA = f"""<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID="{IDP}">
<md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
<md:KeyDescriptor use="signing"><ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:X509Data>
<ds:X509Certificate>{CERT_B64}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>
<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="{IDP}/sso"/>
</md:IDPSSODescriptor></md:EntityDescriptor>"""
ACS = "http://testserver/api/auth/saml/acs"
SP = "http://testserver/api/auth/saml/metadata"


def ts(seconds=0):
    return (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def assertion(aid, in_response_to, *, name="asha@contoso.com", groups=("PLM-Admins",), audience=SP, expires=300):
    a = etree.fromstring(f"""<saml:Assertion xmlns:saml="{SAML}" ID="{aid}" Version="2.0" IssueInstant="{ts()}">
<saml:Issuer>{IDP}</saml:Issuer>
<saml:Subject><saml:NameID>{name}</saml:NameID><saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">
<saml:SubjectConfirmationData InResponseTo="{in_response_to}" Recipient="{ACS}" NotOnOrAfter="{ts(expires)}"/>
</saml:SubjectConfirmation></saml:Subject>
<saml:Conditions NotBefore="{ts(-60)}" NotOnOrAfter="{ts(expires)}"><saml:AudienceRestriction>
<saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions>
<saml:AttributeStatement><saml:Attribute Name="http://schemas.microsoft.com/ws/2008/06/identity/claims/groups">
{''.join(f'<saml:AttributeValue>{g}</saml:AttributeValue>' for g in groups)}</saml:Attribute></saml:AttributeStatement>
</saml:Assertion>""")
    return a


def sign(el, key=KEY, cert=CERT_PEM, alg="rsa-sha256", digest="sha256"):
    return XMLSigner(signature_algorithm=alg, digest_algorithm=digest,
                     c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
        el, key=key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()), cert=cert, reference_uri=el.get("ID"))


def response(*assertions, destination=ACS):
    r = etree.fromstring(f"""<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" ID="_r1" Version="2.0"
IssueInstant="{ts()}" Destination="{destination}"><saml:Issuer xmlns:saml="{SAML}">{IDP}</saml:Issuer>
<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status></samlp:Response>""")
    for a in assertions:
        r.append(a)
    return base64.b64encode(etree.tostring(r)).decode()


@pytest.fixture
def saml(client, monkeypatch):
    st = get_settings()
    for k, v in {"auth_mode": "saml", "saml_idp_metadata": METADATA, "oidc_role_map": {"PLM-Admins": "admin"},
                 "oidc_default_role": "", "oidc_issuer": "", "secret_key": "x" * 40}.items():
        monkeypatch.setattr(st, k, v)
    saml_login.idp_metadata.cache_clear()
    yield
    saml_login.idp_metadata.cache_clear()


def start(client, nxt="/w/plm/review"):
    r = client.get(f"/api/auth/saml/login?next={nxt}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(IDP + "/sso?")
    q = parse_qs(urlparse(r.headers["location"]).query)
    req = etree.fromstring(zlib.decompress(base64.b64decode(q["SAMLRequest"][0]), -15))
    assert req.get("AssertionConsumerServiceURL") == ACS
    return req.get("ID"), q["RelayState"][0]


def post(client, b64, relay):
    return client.post("/api/auth/saml/acs", data={"SAMLResponse": b64, "RelayState": relay}, follow_redirects=False)


def test_saml_sign_in_round_trip(client, saml):
    cfg = client.get("/api/auth/config").json()
    assert cfg["sso"] is True and cfg["sso_login"] == "/api/auth/saml/login"
    md = client.get("/api/auth/saml/metadata")
    assert ACS in md.text and 'WantAssertionsSigned="true"' in md.text
    rid, relay = start(client)
    r = post(client, response(sign(assertion("_a1", rid))), relay)
    assert r.status_code == 303 and r.headers["location"] == "/w/plm/review"
    assert client.get("/api/auth/me").json() == {"user": "asha@contoso.com", "roles": ["admin"], "mode": "saml"}
    # replay of the same assertion is refused
    assert post(client, response(sign(assertion("_a1", rid))), relay).status_code == 401


def test_saml_rejects_attacks(client, saml):
    rid, relay = start(client)
    signed = sign(assertion("_t1", rid))
    signed.find(f".//{{{SAML}}}NameID").text = "mallory@evil.com"                     # tampered after signing
    assert "signature verification failed" in post(client, response(signed), relay).json()["detail"]
    good = sign(assertion("_t2", rid, name="victim@contoso.com", groups=("Nobody",)))
    evil = assertion("_t3", rid, name="mallory@evil.com")                                # unsigned extra assertion
    assert "exactly one assertion" in post(client, response(evil, good), relay).json()["detail"]
    r = post(client, response(sign(assertion("_t4", rid, audience="https://other-app"))), relay)
    assert "audience" in r.json()["detail"]
    r = post(client, response(sign(assertion("_t5", rid, expires=-600))), relay)
    assert r.status_code == 401
    other_key, other_cert = make_cert("attacker")
    r = post(client, response(sign(assertion("_t6", rid), key=other_key,
                                   cert=other_cert.public_bytes(serialization.Encoding.PEM))), relay)
    assert "signature verification failed" in r.json()["detail"]
    r = post(client, response(sign(assertion("_t7", "_someone-elses-request"))), relay)
    assert "subject confirmation" in r.json()["detail"]
    r = post(client, response(sign(assertion("_t8", rid)), destination="https://evil/acs"), relay)
    assert "Destination" in r.json()["detail"]
    assert post(client, response(sign(assertion("_t9", rid))), "forged-relay").status_code == 400
    r = post(client, response(sign(assertion("_t10", rid, groups=("Finance",)))), relay)
    assert r.status_code == 403                                                          # valid user, no role


def test_saml_rejects_sha1(client, saml):
    rid, relay = start(client)
    try:
        weak = sign(assertion("_s1", rid), alg="rsa-sha1", digest="sha1")
    except Exception:
        pytest.skip("signxml refuses to even create SHA-1 signatures")
    assert post(client, response(weak), relay).status_code == 401


def test_saml_strict_checks(client, saml, monkeypatch):
    rid, relay = start(client)
    # SP-initiated flow: an assertion that does not answer our request (no / other InResponseTo) is refused
    r = post(client, response(sign(assertion("_u1", ""))), relay)
    assert r.status_code == 401 and "subject confirmation" in r.json()["detail"]
    r = post(client, response(sign(assertion("_u2", rid, expires=200000))), relay)     # valid for days
    assert "too long" in r.json()["detail"]
    # signature errors don't leak verifier internals
    signed = sign(assertion("_u3", rid))
    signed.find(f".//{{{SAML}}}NameID").text = "x@evil.com"
    assert post(client, response(signed), relay).json()["detail"] == \
        "SAML sign-in rejected: signature verification failed"


def test_saml_metadata_must_be_https(monkeypatch):
    with pytest.raises(saml_login.SAMLError, match="https"):
        saml_login._load_metadata("http://idp.example.com/metadata.xml")
