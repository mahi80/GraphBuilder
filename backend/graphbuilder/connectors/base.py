"""Connector interface, the registry of kinds, and the guarded HTTP helper every connector uses.

Safety rules that live here (so no connector can forget them):
* only http/https, no credentials inside URLs, and no private / loopback / link-local targets unless
  GB_CONNECTORS_ALLOW_PRIVATE=true (every redirect hop is checked again);
* response bodies are capped (GB_CONNECTORS_MAX_BYTES), item counts are capped (GB_CONNECTORS_MAX_ITEMS);
* secrets are read from environment variables whose names start with GB_CONNECTORS_ENV_PREFIX (default GB_CONN_),
  so a connector cannot be pointed at the application's own secrets.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import ipaddress
import json
import os
import re
import socket
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .. import http_retry

REDIRECTS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5


# ── settings (read at call time, so tests and operators can change them without a restart) ───────────────────
def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def allow_private() -> bool:
    return os.environ.get("GB_CONNECTORS_ALLOW_PRIVATE", "").strip().lower() in ("1", "true", "yes", "on")


def max_bytes() -> int:
    return _int_env("GB_CONNECTORS_MAX_BYTES", 20 * 1024 * 1024)


def max_items() -> int:
    return _int_env("GB_CONNECTORS_MAX_ITEMS", 2000)


def timeout_s() -> int:
    return _int_env("GB_CONNECTORS_TIMEOUT_S", 30)


def user_agent() -> str:
    return os.environ.get("GB_CONNECTORS_USER_AGENT", "") or "GraphBuilderBot/1.0"


def env_prefix() -> str:
    return os.environ.get("GB_CONNECTORS_ENV_PREFIX", "GB_CONN_")


# ── errors ───────────────────────────────────────────────────────────────────────────────────────────────────
class ConnectorError(ValueError):
    """A problem a person can act on: `message` says what happened, `hint` says what to try."""

    def __init__(self, message: str, hint: str = "", status: int | None = None):
        super().__init__(message)
        self.hint = hint
        self.status = status


class ConfigError(ConnectorError):
    """The connector's settings are wrong (reported as HTTP 422 by the API)."""


# ── items ────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Item:
    """One document at the source. Give `data` when the listing already has the content, or `load` to fetch it
    only when needed; set `version` (etag, blob sha, last-modified ...) when the source has a cheap change marker,
    so unchanged items are not downloaded again."""

    external_id: str
    title: str = ""
    url: str = ""
    updated_at: dt.datetime | None = None
    filename: str = ""
    data: bytes | str | None = None
    load: Callable[[], bytes | str] | None = None
    version: str = ""

    def content(self) -> bytes:
        d = self.data if self.data is not None else (self.load() if self.load else b"")
        return d.encode("utf-8") if isinstance(d, str) else d


@dataclass
class Field:
    """One form field of a connector's settings (the UI renders forms from these)."""

    name: str
    label: str
    type: str = "string"            # string | text | url | number | boolean | list | choice
    required: bool = False
    secret_env: bool = False        # the value is the NAME of an environment variable holding the secret
    help: str = ""
    default: Any = None
    choices: list[str] = field(default_factory=list)

    def schema(self) -> dict[str, Any]:
        out = {"name": self.name, "label": self.label, "type": self.type, "required": self.required,
               "secret_env": self.secret_env, "help": self.help, "default": self.default}
        if self.choices:
            out["choices"] = self.choices
        return out


COMMON_FIELDS = [
    Field("limit", "Maximum items per run", "number", default=500,
          help="Stop listing after this many items (the server-wide cap GB_CONNECTORS_MAX_ITEMS also applies)."),
    Field("extract", "Extract facts after ingesting", "boolean", default=True,
          help="Queue fact extraction for every new or changed document. Turn off to only store the text."),
]


class Connector:
    """Base class of every connector kind."""

    kind = ""
    label = ""
    description = ""
    fields: list[Field] = []

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        """Yield EVERY item the source has now (items missing from a complete listing are marked gone).
        `since` is the time of the last successful run: a hint only, never a filter."""
        raise NotImplementedError

    def check(self, config: dict[str, Any]) -> None:
        """Extra validation across fields; raise ConfigError."""

    @classmethod
    def all_fields(cls) -> list[Field]:
        return [*cls.fields, *COMMON_FIELDS]


KINDS: dict[str, Connector] = {}


def register(cls: type[Connector]) -> type[Connector]:
    KINDS[cls.kind] = cls()
    return cls


def get_kind(kind: str) -> Connector:
    if kind not in KINDS:
        raise ConfigError(f"unknown connector kind '{kind}' (available: {', '.join(sorted(KINDS))})")
    return KINDS[kind]


# ── config validation ────────────────────────────────────────────────────────────────────────────────────────
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


def _coerce(f: Field, v: Any) -> Any:
    if f.type == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise ConfigError(f"'{f.label}' must be a number")
        try:
            n = int(v)
        except ValueError as e:
            raise ConfigError(f"'{f.label}' must be a whole number") from e
        if n < 0:
            raise ConfigError(f"'{f.label}' cannot be negative")
        return n
    if f.type == "boolean":
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("true", "false", "yes", "no", "1", "0"):
            return v.strip().lower() in ("true", "yes", "1")
        raise ConfigError(f"'{f.label}' must be true or false")
    if f.type == "list":
        if isinstance(v, str):
            v = re.split(r"[\n,]+", v)
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ConfigError(f"'{f.label}' must be a list of text values")
        return [x.strip() for x in v if x.strip()]
    if not isinstance(v, str):
        raise ConfigError(f"'{f.label}' must be text")
    v = v.strip()
    if f.type == "choice" and v not in f.choices:
        raise ConfigError(f"'{f.label}' must be one of: {', '.join(f.choices)}")
    if f.type == "url" and v:
        syntax_check(v)
    if f.secret_env and v:
        if not _ENV_NAME.match(v) or not v.startswith(env_prefix()):
            raise ConfigError(
                f"'{f.label}' must be the NAME of an environment variable starting with {env_prefix()} "
                f"(for example {env_prefix()}{f.name.removesuffix('_env').upper()}), never the secret itself",
                "Set the variable on the API and worker containers, then enter its name here.")
    return v


def validate_config(kind: str, config: dict[str, Any] | None) -> dict[str, Any]:
    """Check a config against the kind's fields and return it normalized (defaults filled in)."""
    conn = get_kind(kind)
    config = dict(config or {})
    fields = {f.name: f for f in conn.all_fields()}
    unknown = sorted(set(config) - set(fields))
    if unknown:
        raise ConfigError(f"unknown setting(s) for a {kind} connector: {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for name, f in fields.items():
        v = config.get(name)
        if v is None or v == "" or v == []:
            if f.required:
                raise ConfigError(f"'{f.label}' is required")
            if f.default is not None:
                out[name] = list(f.default) if isinstance(f.default, list) else f.default
            continue
        out[name] = _coerce(f, v)
    conn.check(out)
    return out


def secret(config: dict[str, Any], name: str, *, required: bool = False) -> str:
    """Read the secret whose environment-variable NAME is stored in config[name]."""
    var = config.get(name) or ""
    if not var:
        if required:
            raise ConnectorError(f"no environment variable is configured for '{name}'",
                                 "Edit the connector and enter the variable's name.")
        return ""
    if not var.startswith(env_prefix()):
        raise ConnectorError(f"environment variable {var} is not allowed (names must start with {env_prefix()})")
    val = os.environ.get(var, "")
    if not val:
        raise ConnectorError(f"environment variable {var} is not set on this server",
                             "Set it on the API and worker containers and restart them.")
    return val


def item_limit(config: dict[str, Any]) -> int:
    """Items a connector may list in one run. The sync asks for one more (`_probe`) so it can tell a listing that
    was cut short from a complete one (only a complete listing may mark items as gone)."""
    return max(1, min(int(config.get("limit") or 500), max_items())) + (1 if config.get("_probe") else 0)


# ── SSRF guard ───────────────────────────────────────────────────────────────────────────────────────────────
def syntax_check(url: str) -> None:
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise ConfigError(f"only http:// and https:// addresses are allowed (got '{url[:80]}')")
    if not p.hostname:
        raise ConfigError(f"'{url[:80]}' is not a complete address")
    if p.username or p.password:
        raise ConfigError("do not put a user name or password inside the address; use the environment-variable fields")


def _resolve(host: str, port: int) -> list[str]:
    return [str(a[4][0]) for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def check_url(url: str) -> None:
    """Refuse addresses that are not http(s) or that point into the private network."""
    syntax_check(url)
    if allow_private():
        return
    p = urlsplit(url)
    host = (p.hostname or "").rstrip(".").lower()
    refusal = ConnectorError(
        f"'{host}' is a private or local address, which connectors may not reach",
        "Use a public address, or have the operator set GB_CONNECTORS_ALLOW_PRIVATE=true for trusted networks.")
    if host == "localhost" or host.endswith(".localhost"):
        raise refusal
    try:
        addrs = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addrs = _resolve(host, p.port or (443 if p.scheme == "https" else 80))
        except OSError as e:
            raise ConnectorError(f"the host name '{host}' could not be found", "Check the address for typos.") from e
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise refusal


# ── HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Resp:
    status: int
    headers: httpx.Headers
    content: bytes
    url: str

    @property
    def text(self) -> str:
        m = re.search(r"charset=([\w-]+)", self.headers.get("content-type", ""), re.I)
        try:
            return self.content.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.content)
        except ValueError as e:
            raise ConnectorError(f"{urlsplit(self.url).hostname} did not answer with JSON",
                                 "Check the base address: it may point at a login page.") from e


def explain(status: int, url: str, what: str = "") -> ConnectorError:
    """A plain-language error for an HTTP status."""
    host = urlsplit(url).hostname or url
    where = what or host
    table = {
        401: (f"{where} rejected the credentials (HTTP 401)",
              "Check that the token / password environment variable is set and has not expired."),
        403: (f"{where} refused access (HTTP 403)",
              "The account is valid but may not read this resource: check its permissions or scopes."),
        404: (f"{where} was not found (HTTP 404)",
              "Check the address, repository, bucket or id; private resources also answer 404 without a token."),
        429: (f"{where} is rate limiting us (HTTP 429)", "Wait a while, run less often, or lower the item limit."),
    }
    msg, hint = table.get(status) or (
        (f"{where} had a server error (HTTP {status})", "This is usually temporary: try again later.")
        if status >= 500 else (f"{where} answered HTTP {status}", "Check the connector's settings."))
    return ConnectorError(msg, hint, status)


def fetch(client: httpx.Client | None, method: str, url: str, *, headers: dict[str, str] | None = None,
          content: bytes | None = None, json_body: Any = None, expect: tuple[int, ...] = (200,),
          allow: tuple[int, ...] = (), what: str = "", cap: int | None = None,
          sign: Callable[[str, str], dict[str, str]] | None = None) -> Resp:
    """One guarded request: SSRF check on every hop, retries with backoff (429 / 5xx / network), capped body.

    Statuses in `expect` or `allow` are returned; anything else raises a ConnectorError in plain language.
    `sign(method, url)` returns extra headers computed per hop (used for AWS SigV4)."""
    http = client or http_retry.shared_client(timeout_s())
    cap = cap or max_bytes()
    base_headers = {"User-Agent": user_agent(), **(headers or {})}
    origin = urlsplit(url).netloc
    for _hop in range(MAX_REDIRECTS + 1):
        check_url(url)
        hop_headers = dict(base_headers)
        if urlsplit(url).netloc != origin:                 # never forward credentials to another host
            hop_headers = {k: v for k, v in hop_headers.items() if k.lower() not in ("authorization", "cookie")}
        elif sign:
            hop_headers.update(sign(method, url))
        kw: dict[str, Any] = {"headers": hop_headers}
        if content is not None:
            kw["content"] = content
        if json_body is not None:
            kw["json"] = json_body

        def send(u: str = url, kw: dict[str, Any] = kw) -> httpx.Response:
            r = http.send(http.build_request(method, u, **kw), stream=True)
            if r.status_code in http_retry.RETRY_STATUS:
                r.close()
            return r

        try:
            r = http_retry.request(send, attempts=4, what=what or urlsplit(url).netloc)
        except httpx.HTTPError as e:
            raise ConnectorError(f"could not reach {urlsplit(url).hostname}: {type(e).__name__}",
                                 "Check the address and that the server is reachable from GraphBuilder.") from e
        try:
            if r.status_code in REDIRECTS and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                if method not in ("GET", "HEAD"):
                    raise ConnectorError(f"{origin} redirected a {method} request", "Use the final address.")
                continue
            if r.status_code not in expect and r.status_code not in allow:
                raise explain(r.status_code, url, what)
            declared = r.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > cap:
                raise ConnectorError(f"{url[:200]} is larger than {cap // (1024 * 1024) or 1} MB; skipped")
            body = bytearray()
            if r.status_code not in http_retry.RETRY_STATUS:
                for part in r.iter_bytes():
                    body += part
                    if len(body) > cap:
                        raise ConnectorError(f"{url[:200]} is larger than {cap // (1024 * 1024) or 1} MB; skipped")
            return Resp(r.status_code, r.headers, bytes(body), url)
        except httpx.HTTPError as e:
            raise ConnectorError(f"the connection to {urlsplit(url).hostname} broke: {type(e).__name__}") from e
        finally:
            r.close()
    raise ConnectorError(f"too many redirects from {origin}")


# ── small shared helpers ─────────────────────────────────────────────────────────────────────────────────────
def safe_xml(data: bytes, what: str = "document") -> ET.Element:
    """Parse XML from an untrusted source; DOCTYPE / ENTITY declarations are refused (entity-expansion attacks)."""
    head = data[:4096].lstrip()
    if head.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in head:
        raise ConnectorError(f"the {what} is UTF-16 encoded, which is not supported")
    if re.search(rb"<!\s*(DOCTYPE|ENTITY)", data, re.I):
        raise ConnectorError(f"the {what} contains a DOCTYPE or ENTITY declaration, which is refused for safety")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise ConnectorError(f"the {what} is not valid XML ({e})", "Check that the address returns XML.") from e


def local(tag: str) -> str:
    """Element name without its namespace."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def child_text(el: ET.Element, *names: str) -> str:
    for c in el:
        if local(c.tag) in names and (c.text or "").strip():
            return (c.text or "").strip()
    return ""


def parse_time(value: str | None) -> dt.datetime | None:
    """ISO 8601 or RFC 2822 timestamps -> aware UTC datetime (None when unreadable)."""
    if not value:
        return None
    value = value.strip()
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            t = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return (t if t.tzinfo else t.replace(tzinfo=dt.UTC)).astimezone(dt.UTC)


def glob_match(path: str, patterns: list[str] | None) -> bool:
    """Path globs where `*` stays inside one folder and `**` crosses folders (`**/*.md`, `docs/**`)."""
    if not patterns:
        return True
    return any(_glob_rx(p).match(path) for p in patterns)


_GLOBS: dict[str, re.Pattern[str]] = {}


def _glob_rx(pattern: str) -> re.Pattern[str]:
    rx = _GLOBS.get(pattern)
    if rx is None:
        out, i = "", 0
        while i < len(pattern):
            if pattern.startswith("**/", i):
                out, i = out + "(?:.*/)?", i + 3
            elif pattern.startswith("**", i):
                out, i = out + ".*", i + 2
            elif pattern[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif pattern[i] == "?":
                out, i = out + "[^/]", i + 1
            else:
                out, i = out + re.escape(pattern[i]), i + 1
        rx = _GLOBS[pattern] = re.compile(out + r"\Z", re.I)
    return rx


def slug(text: str, fallback: str = "item", max_len: int = 120) -> str:
    s = re.sub(r"[^\w.-]+", "-", text or "", flags=re.UNICODE).strip("-.")
    return (s[:max_len].rstrip("-.") or fallback)


def html_to_text(data: bytes | str) -> str:
    """HTML -> text with the same parser uploads use."""
    from ..pipeline.ingest import parse_document

    raw = data.encode("utf-8") if isinstance(data, str) else data
    text = "\n".join(p.text for p in parse_document("page.html", raw))
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
