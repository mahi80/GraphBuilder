"""S3-compatible object storage (AWS S3, MinIO, Ceph, Cloudflare R2 ...): ListObjectsV2 + GET, signed with AWS
Signature Version 4 implemented here with hashlib / hmac (no boto3)."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .base import (
    ConfigError,
    Connector,
    Field,
    Item,
    child_text,
    fetch,
    glob_match,
    item_limit,
    local,
    parse_time,
    register,
    safe_xml,
    secret,
)

EMPTY_SHA = hashlib.sha256(b"").hexdigest()
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


def _q(s: str, safe: str = "") -> str:
    return quote(s, safe="-_.~" + safe)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(method: str, url: str, *, access_key: str, secret_key: str, region: str, service: str = "s3",
                  session_token: str = "", headers: dict[str, str] | None = None, payload_sha: str = EMPTY_SHA,
                  now: dt.datetime | None = None) -> dict[str, str]:
    """Headers (Authorization, x-amz-date, x-amz-content-sha256 ...) that sign one request. `url` must already be
    percent-encoded exactly as it will be sent; `headers` are extra headers to include in the signature."""
    now = now or dt.datetime.now(dt.UTC)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    p = urlsplit(url)
    host = p.hostname or ""
    if p.port and p.port != (443 if p.scheme == "https" else 80):
        host = f"{host}:{p.port}"
    signed = {"host": host, "x-amz-content-sha256": payload_sha, "x-amz-date": amz_date}
    if session_token:
        signed["x-amz-security-token"] = session_token
    for k, v in (headers or {}).items():
        signed[k.lower()] = " ".join(v.split())
    pairs = sorted((k, v) for k, _, v in (part.partition("=") for part in p.query.split("&") if part))
    canonical = "\n".join([
        method, p.path or "/", "&".join(f"{k}={v}" for k, v in pairs),
        "".join(f"{k}:{signed[k]}\n" for k in sorted(signed)), ";".join(sorted(signed)), payload_sha])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in signed.items() if k != "host"}
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={';'.join(sorted(signed))}, Signature={signature}")
    return out


@register
class S3Connector(Connector):
    kind = "s3"
    label = "S3 bucket"
    description = "Objects under a prefix of an S3-compatible bucket (AWS S3, MinIO, Ceph, R2)."
    fields = [
        Field("bucket", "Bucket", required=True),
        Field("prefix", "Prefix", help="Only objects whose key starts with this, e.g. manuals/2025/."),
        Field("include", "Key patterns", "list", help="Globs relative to the prefix, e.g. **/*.pdf. Empty = every object."),
        Field("region", "Region", default="us-east-1"),
        Field("endpoint_url", "Endpoint address", "url",
              help="Leave empty for AWS. For MinIO and others: https://minio.example.com (path-style addressing is used)."),
        Field("access_key_env", "Access key variable", secret_env=True, required=True),
        Field("secret_key_env", "Secret key variable", secret_env=True, required=True),
        Field("session_token_env", "Session token variable", secret_env=True, help="Only for temporary credentials."),
    ]

    def check(self, config: dict[str, Any]) -> None:
        if not _BUCKET.match(config.get("bucket", "")):
            raise ConfigError("'Bucket' is not a valid bucket name (lower-case letters, digits, dots and hyphens)")

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        bucket, prefix, region = config["bucket"], config.get("prefix") or "", config.get("region") or "us-east-1"
        creds = {"access_key": secret(config, "access_key_env", required=True),
                 "secret_key": secret(config, "secret_key_env", required=True),
                 "session_token": secret(config, "session_token_env"), "region": region}
        if config.get("endpoint_url"):
            base = f"{config['endpoint_url'].rstrip('/')}/{bucket}"
        else:
            base = f"https://{bucket}.s3.{region}.amazonaws.com"

        def sign(method: str, url: str) -> dict[str, str]:
            return sigv4_headers(method, url, **creds)

        def get(key: str) -> bytes:
            return fetch(client, "GET", f"{base}/{_q(key, '/')}", sign=sign, what=f"the object {key}").content

        limit, n, token = item_limit(config), 0, ""
        while True:
            q = {"list-type": "2", "max-keys": "1000", "prefix": prefix}
            if token:
                q["continuation-token"] = token
            url = f"{base}/?" + "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(q.items()) if v)
            r = fetch(client, "GET", url, sign=sign, what=f"the bucket {bucket}")
            root = safe_xml(r.content, "bucket listing")
            for obj in root:
                if local(obj.tag) != "Contents":
                    continue
                key = child_text(obj, "Key")
                rel = key[len(prefix):].lstrip("/") if key.startswith(prefix) else key
                if not key or key.endswith("/") or child_text(obj, "Size") == "0" or not glob_match(rel, config.get("include")):
                    continue
                if n >= limit:
                    return
                n += 1
                yield Item(external_id=key, title=key.rsplit("/", 1)[-1], url=f"s3://{bucket}/{key}", filename=key,
                           updated_at=parse_time(child_text(obj, "LastModified")),
                           version=child_text(obj, "ETag").strip('"') or child_text(obj, "LastModified"),
                           load=_loader(get, key))
            token = child_text(root, "NextContinuationToken")
            if child_text(root, "IsTruncated").lower() != "true" or not token:
                return


def _loader(get: Callable[[str], bytes], key: str) -> Callable[[], bytes]:
    return lambda: get(key)
