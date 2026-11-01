"""Open ontology library: one-click import of standard ontologies (FIBO, IOF, SOSA/SSN, GS1, schema.org …).

* Packs are declared in catalog.json (entry modules, license, homepage).
* `owl:imports` are followed recursively so a FIBO domain comes with the FND/Commons modules it builds on.
* Ontology IRIs are resolved to raw GitHub files via catalog resolvers (works offline-from-the-web as long as
  GitHub is reachable); anything unmapped is fetched from the IRI itself with RDF content negotiation.
* Downloads are cached on disk (GB_ONTOLOGY_CACHE) so re-imports and air-gapped re-runs are instant.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import httpx
from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF

from ..config import get_settings
from .importer import ImportReport, OntologyImportError, from_rdf
from .model import Ontology

log = logging.getLogger(__name__)
ACCEPT = "application/rdf+xml, text/turtle;q=0.9, application/ld+json;q=0.8, */*;q=0.1"


def catalog() -> dict[str, Any]:
    return json.loads(resources.files(__package__).joinpath("catalog.json").read_text("utf-8"))


def list_packs() -> list[dict[str, Any]]:
    return [{k: p.get(k) for k in ("id", "name", "domain", "publisher", "license", "homepage", "description")}
            for p in catalog()["packs"]]


def get_pack(pack_id: str) -> dict[str, Any]:
    for p in catalog()["packs"]:
        if p["id"] == pack_id:
            return p
    raise KeyError(pack_id)


def resolve_url(iri: str, resolvers: list[dict[str, str]]) -> str:
    """Map an ontology IRI to a downloadable URL (raw GitHub when a resolver matches)."""
    for r in resolvers:
        if iri == r["prefix"] or iri.startswith(r["prefix"]):
            rest = iri[len(r["prefix"]):].strip("/")
            return r["template"].replace("{path}", rest) if "{path}" in r["template"] else r["template"]
    return iri


@dataclass
class FetchResult:
    graph: Graph
    files: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)


class Fetcher:
    def __init__(self, cache_dir: str | None = None, client: httpx.Client | None = None, timeout: float = 30):
        self.cache = Path(cache_dir or get_settings().ontology_cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.http = client or httpx.Client(timeout=timeout, follow_redirects=True, headers={"Accept": ACCEPT})

    def get(self, url: str) -> bytes:
        key = self.cache / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".rdf")
        if key.exists() and key.stat().st_size > 0:
            return key.read_bytes()
        r = self.http.get(url)
        if r.status_code != 200:
            raise OntologyImportError(f"HTTP {r.status_code} for {url}")
        tmp = key.with_suffix(".part")
        tmp.write_bytes(r.content)
        tmp.replace(key)
        return r.content


def _parse(data: bytes, url: str) -> Graph:
    g = Graph()
    low = url.lower()
    fmt = ("turtle" if low.endswith(".ttl") else "json-ld" if low.endswith((".jsonld", ".json")) else
           "nt" if low.endswith(".nt") else None)
    if fmt:
        return g.parse(data=data, format=fmt)
    for f in ("xml", "turtle", "json-ld"):
        try:
            return Graph().parse(data=data, format=f)
        except Exception:  # try the next serialisation
            continue
    raise OntologyImportError(f"could not parse {url}")


def fetch_closure(entries: list[str], *, follow_imports: bool = True, max_files: int = 100,
                  fetcher: Fetcher | None = None, resolvers: list[dict[str, str]] | None = None) -> FetchResult:
    """Download entry modules and (optionally) everything they owl:import, breadth-first."""
    fetcher = fetcher or Fetcher()
    resolvers = resolvers if resolvers is not None else catalog()["resolvers"]
    merged = Graph()
    res = FetchResult(graph=merged)
    queue = list(dict.fromkeys(entries))
    seen: set[str] = set()
    while queue and len(res.files) < max_files:
        iri = queue.pop(0)
        if iri in seen:
            continue
        seen.add(iri)
        url = resolve_url(iri, resolvers)
        try:
            g = _parse(fetcher.get(url), url)
        except Exception as e:
            # mapped mirror missing this module -> try the IRI itself (works where the publisher site is reachable)
            if url != iri:
                try:
                    g = _parse(fetcher.get(iri), iri)
                    url = iri
                except Exception:
                    res.unresolved.append(iri)
                    log.info("unresolved import %s (%s)", iri, e)
                    continue
            else:
                res.unresolved.append(iri)
                continue
        merged += g
        res.files.append(url)
        if follow_imports:
            for o in g.objects(None, OWL.imports):
                if isinstance(o, URIRef) and str(o) not in seen:
                    queue.append(str(o))
    if len(res.files) >= max_files and queue:
        res.unresolved.extend(f"(not followed, max_files reached) {q}" for q in queue[:20])
    return res


def import_pack(pack_id: str, *, max_classes: int = 5000, include_namespaces: list[str] | None = None,
                fetcher: Fetcher | None = None) -> tuple[Ontology, ImportReport, FetchResult]:
    pack = get_pack(pack_id)
    fr = fetch_closure(pack["entry"], follow_imports=pack.get("follow_imports", True),
                       max_files=pack.get("max_files", 100), fetcher=fetcher)
    if not fr.files:
        raise OntologyImportError(f"could not download any module for {pack_id}: {fr.unresolved[:3]}")
    onto, rep = from_rdf(fr.graph, include_namespaces=include_namespaces or pack.get("include_namespaces"),
                         max_classes=max_classes, name=pack_id)
    onto = onto.model_copy(update={"description": f"{pack['name']} — {pack['publisher']} ({pack['license']})"})
    rep.warnings = [*rep.warnings, *[f"unresolved import: {u}" for u in fr.unresolved[:15]]]
    return onto, rep, fr


def count_triples_by_type(g: Graph) -> dict[str, int]:
    return {"triples": len(g), "classes": len(set(g.subjects(RDF.type, OWL.Class)))}
