"""Read chunks from an existing RAG index (Azure AI Search, or a JSONL export of any vector store).

One YAML file describes all indexes (e.g. one per product), the field names, and each index's product/version:

    endpoint: https://contoso-search.search.windows.net
    api_key_env: GB_AZURE_SEARCH_KEY          # unset / empty -> Entra ID (DefaultAzureCredential)
    fields: {id: chunk_id, text: content, parent: parent_id, url: url, title: title, breadcrumb: breadcrumb}
    order_by: chunk_id                        # a sortable field: lets the import page past Azure's 100k $skip limit
    indexes:
      - {index: tc-2412-docs, product: Teamcenter, version: "2412"}
      - {index: nx-2406-docs, product: NX, version: "2406", filter: "lang eq 'en'"}
      - {jsonl: /data/exports/polarion-2410.jsonl, name: polarion-2410, product: Polarion, version: "2410"}

Amazon OpenSearch (managed domain or Serverless) works the same way; existing vectors are not needed or touched:

    opensearch: {endpoint: https://search-docs-xyz.ap-south-1.es.amazonaws.com, auth: sigv4, service: es,
                 region: ap-south-1}           # service: aoss for OpenSearch Serverless; auth: basic -> user/password env
    indexes:
      - {opensearch_index: nx-2406-chunks, product: NX, version: "2406"}
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field, model_validator

from .. import http_retry

API_VERSION = "2024-07-01"
PAGE = 1000
SKIP_LIMIT = 100_000       # Azure AI Search rejects $skip > 100000


class FieldMap(BaseModel):
    id: str = "chunk_id"
    text: str = "content"
    parent: str = "parent_id"
    url: str = "url"
    title: str = "title"
    breadcrumb: str | list[str] = "breadcrumb"   # one field, or several joined with " > " (book, chapter, title)
    product: str = ""          # set when the product/version is a field in the documents (overrides the index value)
    version: str = ""

    def select(self) -> list[str]:
        out: list[str] = []
        for v in self.model_dump().values():
            out += v if isinstance(v, list) else [v]
        return [f for f in dict.fromkeys(out) if f]


class MetaEntity(BaseModel):
    """A metadata field whose values are entities of one class (e.g. `application` -> Application)."""

    field: str
    class_: str = Field(alias="class")
    split: str = ""                     # for plain strings holding several values, e.g. ";" or ","
    scope: str = ""                     # key the entity within another field's value, e.g. chapter_title within
    description: str = ""               # book_id, so "Installation" in two books stays two chapters

    model_config = {"populate_by_name": True}


STANDARDS = (r"\b(?:21 CFR Part \d+|CFR 21 Part \d+|(?:ISO|IEC|ISO/IEC|IEEE|SAE|EN|DIN|ASME|ANSI|AS)[ /-]?"
             r"\d{3,6}(?:-\d+)?(?:[:-]\d{4})?|DO-\d{3}[A-C]?|MIL-STD-\d+[A-Z]?|ASPICE|GDPR|CMMI|IATF \d+)")


class ContentRules(BaseModel):
    """Entities from the chunk text, for indexes whose metadata fields are empty (or as extra signal).

    No LLM: standards by pattern, DITA markup that survived chunking (<uicontrol>, <keyword>, <menucascade> ...),
    and cross-reference link text (a link whose target was dropped leaves its text set off by double spaces,
    e.g. "see  Reviewing and Approving Work Items )"), which is resolved to the topic with that title."""

    when: str = "always"                # always | no_metadata (only chunks whose mapped entity fields are all empty)
    standards: bool = True
    standard_class: str = "Standard"
    tags: dict[str, str] = Field(default_factory=lambda: {"menucascade": "MenuPath", "keyword": "Term",
                                                          "uicontrol": "UIElement"})
    ignore: list[str] = Field(default_factory=lambda: [      # generic UI words: they would link every topic
        "OK", "Cancel", "Apply", "Save", "Close", "Edit", "Delete", "Yes", "No", "Next", "Back", "Finish", "Submit",
        "Continue", "Log in", "Login", "Help", "Open", "New", "Add", "Remove", "Select", "Browse", "Search"])
    xrefs: bool = True
    parent_class: str = "DocEntity"     # common parent of the content classes (range of `relation`)
    relation: str = "mentions"          # topic -> content entity
    xref_relation: str = "refersTo"     # topic -> topic
    min_len: int = 3
    max_len: int = 60
    max_per_chunk: int = 20
    max_xref_targets: int = 3           # a link text matching several topic titles links to at most this many


class MetaTopic(BaseModel):
    """One node per documentation topic, shared by all chunks of that topic."""

    id: str = "parents"                 # field holding the topic id (several chunks share it)
    name: str = "title"
    type: str = "topic_type"            # e.g. task / concept / reference
    classes: dict[str, str] = Field(default_factory=lambda: {"task": "Task", "concept": "Concept",
                                                             "reference": "Reference"})
    default: str = "Topic"


class MetaRelation(BaseModel):
    """A relation between the values of two fields on the same chunk (`topic` = the chunk's topic node)."""

    from_: str = Field(alias="from")
    relation: str
    to: str
    description: str = ""

    model_config = {"populate_by_name": True}


class MetadataMap(BaseModel):
    """Index metadata -> graph, with no LLM: entities from fields, relations from fields on the same chunk.

    Facts are approved as `process:metadata` (or left for review with `review: true`) and cite the chunk."""

    entities: list[MetaEntity] = Field(default_factory=list)
    topic: MetaTopic | None = None
    relations: list[MetaRelation] = Field(default_factory=list)
    prompt: list[str] = Field(default_factory=list)      # fields shown to the extractor as context
    skip_if: dict[str, list[str]] = Field(default_factory=dict)   # e.g. {access: [internal]}: not imported
    content: ContentRules | None = None  # entities from the text when metadata fields are empty
    review: bool = False
    max_values: int = 25                # per field per chunk (guards against runaway collections)

    def fields(self) -> list[str]:
        out = [e.field for e in self.entities] + [e.scope for e in self.entities if e.scope] + list(self.prompt)
        out += list(self.skip_if)
        if self.topic:
            out += [self.topic.id, self.topic.name, self.topic.type]
        return [f for f in dict.fromkeys(out) if f]

    @model_validator(mode="after")
    def _endpoints(self):
        known = {e.field for e in self.entities} | ({"topic"} if self.topic else set())
        for r in self.relations:
            for end in (r.from_, r.to):
                if end not in known:
                    raise ValueError(f"metadata relation {r.relation}: '{end}' is not a mapped entity field"
                                     f"{' or topic' if self.topic else ''}")
        if self.content and not self.topic:
            raise ValueError("metadata.content needs metadata.topic: content entities attach to the chunk's topic")
        if self.content and self.content.when not in ("always", "no_metadata"):
            raise ValueError("metadata.content.when must be 'always' or 'no_metadata'")
        return self


class OpenSearchConn(BaseModel):
    endpoint: str = ""
    auth: str = "sigv4"                 # sigv4 | basic | none
    service: str = "es"                 # es (managed domain) | aoss (Serverless)
    region: str = ""
    username_env: str = "GB_OPENSEARCH_USER"
    password_env: str = "GB_OPENSEARCH_PASSWORD"


class SourceDef(BaseModel):
    index: str = ""                     # Azure AI Search index name
    opensearch_index: str = ""          # or an Amazon OpenSearch index
    jsonl: str = ""                     # or a JSONL export
    name: str = ""                      # display/source name (defaults to index name / file stem)
    product: str = ""
    version: str = ""
    endpoint: str = ""                  # overrides the file-level endpoint
    filter: str = ""                    # OData filter, e.g. "lang eq 'en'"
    order_by: str | None = None
    fields: FieldMap | None = None
    enabled: bool = True
    workspace: str = ""                 # GraphBuilder workspace (= Cosmos graph) for this index; default: from name
    # Query-time search on the index's OWN embeddings (no copying, no re-embedding):
    vector_field: str = ""              # e.g. contentVector (Azure) / embedding (OpenSearch knn_vector)
    vectorizer: bool = False            # Azure index has an integrated vectorizer -> send the query as text
    semantic_config: str = ""           # Azure semantic ranker configuration name (optional)
    metadata: MetadataMap | None = None # overrides the file-level metadata mapping

    @property
    def ws(self) -> str:
        return self.workspace or re.sub(r"[^a-z0-9-]+", "-", self.name.lower()).strip("-")[:63]

    @model_validator(mode="after")
    def _one_kind(self):
        if sum(map(bool, (self.index, self.opensearch_index, self.jsonl))) != 1:
            raise ValueError("each source needs exactly one of `index`, `opensearch_index` or `jsonl`")
        self.name = self.name or self.index or self.opensearch_index or Path(self.jsonl).stem
        return self


class SourcesFile(BaseModel):
    endpoint: str = ""
    api_key_env: str = "GB_AZURE_SEARCH_KEY"
    api_version: str = API_VERSION
    fields: FieldMap = Field(default_factory=FieldMap)
    metadata: MetadataMap | None = None # metadata -> graph mapping for every index (one schema for all 50)
    order_by: str | None = None
    opensearch: OpenSearchConn = Field(default_factory=OpenSearchConn)
    # ontology for workspaces created by the import (first that is set wins)
    ontology_from: str = ""             # copy the active ontology of this workspace (shared PLM ontology)
    library: str = ""                   # or an open-library pack id, e.g. iof-core
    seed: str = ""                      # or a seed name, e.g. bfsi
    indexes: list[SourceDef] = Field(default_factory=list)
    # Retrieval (rag retrieve / POST /api/rag/retrieve)
    aliases: dict[str, list[str]] = Field(default_factory=dict)   # product -> other names, e.g. {Teamcenter: [TC]}
    query_filter: str = ""              # OData filter added to every retrieval query, e.g. "access ne 'internal'"
    # graph seeds: entities named in the question are looked up tier by tier (titles first, then content terms);
    # a later tier is only searched when the earlier ones found fewer than k entities. Empty: one search, all classes.
    seed_tiers: list[list[str]] = Field(default_factory=list)

    def get(self, name: str) -> SourceDef:
        for s in self.indexes:
            if s.name == name:
                return s
        raise KeyError(f"unknown source '{name}' (configured: {', '.join(x.name for x in self.indexes)})")


def load_sources(path: str | Path) -> SourcesFile:
    """From a file path, or s3://bucket/key (read with the task role on AWS)."""
    spath = str(path)
    if spath.startswith("s3://"):
        import boto3

        bucket, _, key = spath[5:].partition("/")
        try:
            text = boto3.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read().decode()
        except Exception as e:
            raise FileNotFoundError(f"RAG sources file not readable: {spath} ({e})") from e
        p = Path(key)
    else:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"RAG sources file not found: {p} (set GB_RAG_SOURCES_FILE)")
        text = p.read_text()
    if p.suffix.lower() in (".yaml", ".yml"):
        import yaml

        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    return SourcesFile(**data)


class Record(BaseModel):
    external_id: str
    text: str
    parent_id: str = ""
    url: str = ""
    title: str = ""
    breadcrumb: str = ""
    product: str = ""
    version: str = ""
    meta: dict[str, list[str]] = Field(default_factory=dict)   # mapped metadata fields -> values


def meta_map(cfg: SourcesFile, src: SourceDef) -> MetadataMap | None:
    return src.metadata or cfg.metadata


def select_fields(cfg: SourcesFile, src: SourceDef) -> list[str]:
    f = src.fields or cfg.fields
    mm = meta_map(cfg, src)
    return list(dict.fromkeys(f.select() + (mm.fields() if mm else [])))


def _values(v: Any, split: str = "") -> list[str]:
    if v is None:
        return []
    items = v if isinstance(v, list) else [v]
    out: list[str] = []
    for x in items:
        if x is None:
            continue
        sx = str(x).strip()
        if sx.startswith("[") and sx.endswith("]"):     # a JSON list stored in a string, e.g. command_context "[]"
            try:
                got = json.loads(sx)
            except ValueError:
                got = None
            if isinstance(got, list):
                out += _values(got, split)
                continue
        parts = str(x).split(split) if split else [str(x)]
        out += [p.strip() for p in parts if p.strip()]
    return list(dict.fromkeys(out))


def _str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, list):          # breadcrumbs are sometimes stored as a collection
        return " > ".join(str(x) for x in v)
    return str(v)


def _breadcrumb(doc: dict[str, Any], f: FieldMap) -> str:
    if isinstance(f.breadcrumb, list):
        parts = [_str(doc.get(x)) for x in f.breadcrumb]
        return " > ".join(dict.fromkeys(p for p in parts if p))
    return _str(doc.get(f.breadcrumb)) if f.breadcrumb else ""


def to_record(doc: dict[str, Any], f: FieldMap, src: SourceDef, mm: MetadataMap | None = None) -> Record | None:
    ext_id, text = _str(doc.get(f.id)), _str(doc.get(f.text))
    if not ext_id or not text.strip():
        return None
    meta: dict[str, list[str]] = {}
    if mm:
        for field, bad in mm.skip_if.items():
            if set(_values(doc.get(field))) & set(bad):
                return None
        splits = {e.field: e.split for e in mm.entities}
        for field in mm.fields():
            vals = _values(doc.get(field), splits.get(field, ""))[: mm.max_values]
            if vals:
                meta[field] = vals
    return Record(external_id=ext_id, text=text, parent_id=_str(doc.get(f.parent)) if f.parent else "",
                  url=_str(doc.get(f.url)) if f.url else "", title=_str(doc.get(f.title)) if f.title else "",
                  breadcrumb=_breadcrumb(doc, f),
                  product=(_str(doc.get(f.product)) if f.product else "") or src.product,
                  version=(_str(doc.get(f.version)) if f.version else "") or src.version, meta=meta)


class _Token:
    """Entra ID token for Azure AI Search, refreshed before expiry."""

    def __init__(self):
        self._cred, self._tok = None, None

    def header(self) -> dict[str, str]:
        if self._tok is None or self._tok.expires_on - time.time() < 300:
            if self._cred is None:
                from azure.identity import DefaultAzureCredential

                self._cred = DefaultAzureCredential()
            self._tok = self._cred.get_token("https://search.azure.com/.default")
        return {"Authorization": f"Bearer {self._tok.token}"}


def _odata_str(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def iter_azure(cfg: SourcesFile, src: SourceDef, *, client: httpx.Client | None = None,
               limit: int | None = None, on_total=None) -> Iterator[dict[str, Any]]:
    """Stream every document of an index. Uses key-range paging on `order_by` (no 100k limit) when configured."""
    endpoint = (src.endpoint or cfg.endpoint).rstrip("/")
    if not endpoint:
        raise ValueError("no Azure AI Search endpoint configured")
    order_by = src.order_by if src.order_by is not None else cfg.order_by
    key = os.environ.get(cfg.api_key_env, "") if cfg.api_key_env else ""
    tok = None if key else _Token()
    http = client or httpx.Client(timeout=120)
    url = f"{endpoint}/indexes/{src.index}/docs/search"
    last, skip, n = None, 0, 0
    while True:
        filters = [x for x in (src.filter, f"{order_by} gt {_odata_str(last)}" if order_by and last is not None else "")
                   if x]
        first = last is None and skip == 0
        body: dict[str, Any] = {"search": "*", "select": ",".join(select_fields(cfg, src)), "top": PAGE,
                                "count": bool(first and on_total)}     # total once, for the progress bar
        if filters:
            body["filter"] = " and ".join(f"({x})" for x in filters)
        if order_by:
            body["orderby"] = f"{order_by} asc"
        else:
            if skip >= SKIP_LIMIT:
                raise ValueError(f"{src.index}: more than {SKIP_LIMIT} chunks; set `order_by` to a sortable, "
                                 "filterable field (e.g. the key) so the import can page by key range")
            body["skip"] = skip
        headers = {"api-key": key} if key else tok.header()
        r = http_retry.post(http, url, attempts=6, what=f"{src.index} page", params={"api-version": cfg.api_version},
                            json=body, headers=headers)      # 408/429/5xx/connection errors, Retry-After honoured
        if r.status_code == 403 or r.status_code == 401:
            raise PermissionError(f"{src.index}: access denied ({r.status_code}); needs an api key or the "
                                  "'Search Index Data Reader' role")
        r.raise_for_status()
        data = r.json()
        if first and on_total and isinstance(data.get("@odata.count"), int):
            on_total(min(data["@odata.count"], limit) if limit else data["@odata.count"])
        docs = data.get("value", [])
        for d in docs:
            yield d
            n += 1
            if limit and n >= limit:
                return
        if len(docs) < PAGE:
            return
        if order_by:
            last = _str(docs[-1].get(order_by))
        else:
            skip += len(docs)


OS_WINDOW = 10_000      # OpenSearch index.max_result_window default


def _os_auth(conn: OpenSearchConn):
    if conn.auth == "basic":
        return httpx.BasicAuth(os.environ.get(conn.username_env, ""), os.environ.get(conn.password_env, ""))
    if conn.auth == "sigv4":
        return _SigV4(conn.region or os.environ.get("AWS_REGION", ""), conn.service)
    return None


class _SigV4(httpx.Auth):
    """AWS SigV4 for OpenSearch (service `es` for domains, `aoss` for Serverless), using the boto3 credential chain."""

    requires_request_body = True

    def __init__(self, region: str, service: str):
        self.region, self.service = region, service

    def auth_flow(self, request):
        import boto3
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        creds = boto3.Session().get_credentials()
        if creds is None:
            raise PermissionError("no AWS credentials for OpenSearch SigV4 auth")
        aws = AWSRequest(method=request.method, url=str(request.url), data=request.content,
                         headers={"Content-Type": "application/json", "host": request.url.host})
        if self.service == "aoss":
            import hashlib

            aws.headers["x-amz-content-sha256"] = hashlib.sha256(request.content or b"").hexdigest()
        SigV4Auth(creds.get_frozen_credentials(), self.service, self.region).add_auth(aws)
        for k, v in aws.headers.items():
            request.headers[k] = v
        yield request


def iter_opensearch(cfg: SourcesFile, src: SourceDef, *, client: httpx.Client | None = None,
                    limit: int | None = None, on_total=None) -> Iterator[dict[str, Any]]:
    """Stream an OpenSearch index. With `order_by` (a sortable keyword/numeric field) it pages with search_after,
    so there is no 10k window limit; without it, from/size up to 10,000 documents."""
    conn = cfg.opensearch
    endpoint = (src.endpoint or conn.endpoint).rstrip("/")
    if not endpoint:
        raise ValueError("no OpenSearch endpoint configured (opensearch.endpoint)")
    order_by = src.order_by if src.order_by is not None else cfg.order_by
    http = client or httpx.Client(timeout=120, auth=_os_auth(conn))
    wanted = [x for x in select_fields(cfg, src) if x != "_id"]
    after, offset, n = None, 0, 0
    while True:
        first = after is None and offset == 0
        body: dict[str, Any] = {"size": PAGE, "_source": wanted,
                                "query": {"query_string": {"query": src.filter}} if src.filter else {"match_all": {}}}
        if first and on_total:
            body["track_total_hits"] = True
        if order_by:
            body["sort"] = [{order_by: "asc"}]
            if after is not None:
                body["search_after"] = after
        else:
            if offset >= OS_WINDOW:
                raise ValueError(f"{src.opensearch_index}: more than {OS_WINDOW} chunks; set `order_by` to a sortable "
                                 "keyword/numeric field so the import can page with search_after")
            body["from"] = offset
        for attempt in range(5):
            r = http.post(f"{endpoint}/{src.opensearch_index}/_search", json=body)
            if r.status_code in (429, 503):
                time.sleep(min(2 ** attempt, 30))
                continue
            break
        if r.status_code in (401, 403):
            raise PermissionError(f"{src.opensearch_index}: access denied ({r.status_code}); check the IAM role / "
                                  "data access policy (Serverless) or the fine-grained access mapping")
        r.raise_for_status()
        res = r.json().get("hits", {})
        tot = res.get("total")
        if first and on_total and tot is not None:
            tot = tot.get("value") if isinstance(tot, dict) else tot
            if isinstance(tot, int):
                on_total(min(tot, limit) if limit else tot)
        hits = res.get("hits", [])
        for h in hits:
            d = dict(h.get("_source") or {})
            d.setdefault("_id", h.get("_id"))
            yield d
            n += 1
            if limit and n >= limit:
                return
        if len(hits) < PAGE:
            return
        if order_by:
            after = hits[-1].get("sort")
        else:
            offset += len(hits)


class Hit(BaseModel):
    external_id: str
    score: float = 0.0


def search_index(cfg: SourcesFile, src: SourceDef, query: str, *, k: int = 20, query_vector: list[float] | None = None,
                 product: str | None = None, version: str | None = None,
                 client: httpx.Client | None = None) -> list[Hit]:
    """Hybrid search on the chatbot's existing index: BM25 + its own vectors (+ semantic ranker on Azure).

    The query vector must come from the SAME embedding model the index was built with, unless the Azure index has an
    integrated vectorizer (vectorizer: true), in which case the service embeds the query text itself."""
    f = src.fields or cfg.fields
    if src.opensearch_index:
        conn = cfg.opensearch
        http = client or httpx.Client(timeout=60, auth=_os_auth(conn))
        filt = [{"term": {fld: val}} for fld, val in ((f.product, product), (f.version, version)) if fld and val]
        should: list[dict[str, Any]] = [{"match": {f.text: {"query": query}}}]
        if src.vector_field and query_vector:
            should.append({"knn": {src.vector_field: {"vector": query_vector, "k": k}}})
        body = {"size": k, "_source": [x for x in (f.id,) if x != "_id"],
                "query": {"bool": {"should": should, "filter": filt}}}
        r = http.post(f"{(src.endpoint or conn.endpoint).rstrip('/')}/{src.opensearch_index}/_search", json=body)
        r.raise_for_status()
        return [Hit(external_id=_str((h.get("_source") or {}).get(f.id) if f.id != "_id" else h.get("_id")),
                    score=float(h.get("_score") or 0)) for h in r.json().get("hits", {}).get("hits", [])]
    endpoint = (src.endpoint or cfg.endpoint).rstrip("/")
    key = os.environ.get(cfg.api_key_env, "") if cfg.api_key_env else ""
    headers = {"api-key": key} if key else _Token().header()
    filters = [x for x in (src.filter,) if x]
    for fld, val in ((f.product, product), (f.version, version)):
        if fld and val:
            filters.append(f"{fld} eq {_odata_str(val)}")
    body: dict[str, Any] = {"search": query, "top": k, "select": f.id}
    if filters:
        body["filter"] = " and ".join(f"({x})" for x in filters)
    if src.vector_field and (src.vectorizer or query_vector):
        vq: dict[str, Any] = {"k": max(k, 50), "fields": src.vector_field}
        vq.update({"kind": "text", "text": query} if src.vectorizer else {"kind": "vector", "vector": query_vector})
        body["vectorQueries"] = [vq]
    if src.semantic_config:
        body.update({"queryType": "semantic", "semanticConfiguration": src.semantic_config})
    http = client or httpx.Client(timeout=60)
    r = http_retry.post(http, f"{endpoint}/indexes/{src.index}/docs/search", attempts=2, what=f"{src.index} search",
                        params={"api-version": cfg.api_version}, json=body, headers=headers)
    r.raise_for_status()
    return [Hit(external_id=_str(d.get(f.id)), score=float(d.get("@search.rerankerScore") or d.get("@search.score") or 0))
            for d in r.json().get("value", [])]


def iter_jsonl(src: SourceDef, *, limit: int | None = None, on_total=None) -> Iterator[dict[str, Any]]:
    if on_total:          # one cheap pass over the file for the progress bar
        with open(src.jsonl, "rb") as fh:
            n = sum(1 for line in fh if line.strip())
        on_total(min(n, limit) if limit else n)
    with open(src.jsonl, encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            if limit and i >= limit:
                return
            if line.strip():
                yield json.loads(line)


def iter_records(cfg: SourcesFile, src: SourceDef, *, client: httpx.Client | None = None,
                 limit: int | None = None, on_total=None) -> Iterator[Record]:
    """Records of one index. `on_total(n)` is called once with the index's document count when the backend
    reports it (Azure $count, OpenSearch track_total_hits, JSONL line count)."""
    f = src.fields or cfg.fields
    if src.jsonl:
        docs = iter_jsonl(src, limit=limit, on_total=on_total)
    elif src.opensearch_index:
        docs = iter_opensearch(cfg, src, client=client, limit=limit, on_total=on_total)
    else:
        docs = iter_azure(cfg, src, client=client, limit=limit, on_total=on_total)
    mm = meta_map(cfg, src)
    for d in docs:
        rec = to_record(d, f, src, mm)
        if rec is not None:
            yield rec
