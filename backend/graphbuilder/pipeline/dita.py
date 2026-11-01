"""DITA ingestion: ditamaps/bookmaps, topics, conref / conkeyref / keyref, glossary entries.

Produces one "page" per topic, prefixed with a breadcrumb header such as
  [Teamcenter Admin > Workflows > Creating a workflow template]  (task)
so every chunk and every extracted fact keeps its place in the documentation tree.

XML is parsed with defusedxml (no external entities / DTD fetching / entity expansion attacks).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as SafeET

from .ingest import Page

log = logging.getLogger(__name__)

TOPIC_TYPES = {"topic", "concept", "task", "reference", "glossentry", "glossgroup", "troubleshooting", "learningContent"}
MAP_ROOTS = {"map", "bookmap", "subjectScheme"}
SKIP_ELEMENTS = {"prolog", "titlealts", "related-links", "draft-comment", "required-cleanup", "data", "foreign",
                 "indexterm", "fn"}
BLOCK = {"p", "li", "dt", "dd", "note", "section", "example", "shortdesc", "context", "result", "postreq",
         "prereq", "info", "stepresult", "lq", "pre", "codeblock", "screen", "title", "glossdef", "glossterm",
         "cause", "remedy", "condition", "responsibleParty"}
MAX_DEPTH = 8


@dataclass
class DitaDoc:
    title: str
    pages: list[Page]
    glossary: list[tuple[str, str]] = field(default_factory=list)   # (term, definition)
    metadata: dict[str, list[str]] = field(default_factory=dict)    # prodname, platform, audience …
    topics: int = 0
    unresolved: list[str] = field(default_factory=list)


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


def _parse(path: Path) -> Element:
    return SafeET.parse(str(path), forbid_dtd=False, forbid_entities=True, forbid_external=True).getroot()


def is_dita_file(name: str, head: bytes = b"") -> bool:
    low = name.lower()
    if low.endswith((".dita", ".ditamap", ".bookmap")):
        return True
    if low.endswith(".xml") and head:
        sniff = head[:2000].decode("utf-8", "ignore")
        return bool(re.search(r"<!DOCTYPE\s+(map|bookmap|topic|concept|task|reference|glossentry)\b", sniff)
                    or re.search(r"<(map|bookmap|concept|task|reference|glossentry)[\s>]", sniff))
    return False


class _Resolver:
    """Loads topics/maps relative to their file, resolves conref/conkeyref/keyref and caches parsed files."""

    def __init__(self, keys: dict[str, dict] | None = None):
        self.cache: dict[Path, Element] = {}
        self.keys: dict[str, dict] = keys or {}
        self.unresolved: list[str] = []

    def load(self, path: Path) -> Element | None:
        path = path.resolve()
        if path not in self.cache:
            try:
                self.cache[path] = _parse(path)
            except Exception as e:  # malformed or missing file
                self.unresolved.append(f"{path.name}: {e}")
                return None
        return self.cache[path]

    def find_by_ref(self, base: Path, ref: str) -> Element | None:
        """ref = 'file.dita#topicid/elemid' | '#topicid/elemid' | 'file.dita#topicid' | 'file.dita'."""
        file_part, _, frag = ref.partition("#")
        root = self.load((base.parent / file_part) if file_part else base)
        if root is None:
            return None
        if not frag:
            return root
        ids = frag.split("/")
        target = None
        for el in root.iter():
            if el.get("id") == ids[-1]:
                if len(ids) == 1 or self._ancestor_topic_id(root, el) in (ids[0], None):
                    target = el
                    break
        if target is None:
            self.unresolved.append(f"conref {ref}")
        return target

    @staticmethod
    def _ancestor_topic_id(root: Element, el: Element) -> str | None:
        parents = {c: p for p in root.iter() for c in p}
        cur = el
        while cur is not None:
            if _local(cur.tag) in TOPIC_TYPES and cur is not el:
                return cur.get("id")
            cur = parents.get(cur)
        return root.get("id")

    def key_text(self, key: str) -> str | None:
        k = self.keys.get(key)
        return k.get("text") if k else None


def collect_keys(map_root: Element, map_path: Path, res: _Resolver, depth: int = 0) -> None:
    """keydef / topicref @keys -> {text (from topicmeta keywords/navtitle), href}. First definition wins."""
    if depth > MAX_DEPTH:
        return
    for el in map_root.iter():
        keys = el.get("keys")
        if keys:
            text = None
            for kw in el.iter():
                if _local(kw.tag) in ("keyword", "navtitle", "linktext") and (kw.text or "").strip():
                    text = "".join(kw.itertext()).strip()
                    break
            href = el.get("href")
            for k in keys.split():
                res.keys.setdefault(k, {"text": text, "href": str(map_path.parent / href) if href else None})
        if _local(el.tag) in ("mapref",) or (el.get("format") == "ditamap" and el.get("href")):
            sub = res.load(map_path.parent / el.get("href"))
            if sub is not None:
                collect_keys(sub, (map_path.parent / el.get("href")).resolve(), res, depth + 1)


def _render(el: Element, base: Path, res: _Resolver, out: list[str], depth: int = 0, step_no: list[int] | None = None):
    """Structure-aware text rendering of a DITA element tree."""
    if depth > 40:
        return
    tag = _local(el.tag)
    if tag in SKIP_ELEMENTS or el.get("print") == "no" and tag != "topic":
        return
    # content references
    ref = el.get("conref")
    if not ref and el.get("conkeyref"):
        key, _, rest = el.get("conkeyref").partition("/")
        k = res.keys.get(key)
        if k and k.get("href"):
            ref = f"{Path(k['href']).name}#{rest}" if rest else Path(k["href"]).name
            base = Path(k["href"])
    if ref:
        target = res.find_by_ref(base, ref)
        if target is not None and target is not el:
            _render(target, base if "#" in ref and not ref.split("#")[0] else
                    (base.parent / ref.split("#")[0]), res, out, depth + 1, step_no)
        return
    if el.get("keyref") and tag in ("keyword", "ph", "term", "xref", "abbreviated-form", "tm", "cite"):
        txt = res.key_text(el.get("keyref").split("/")[0])
        if txt:
            out.append(txt + (el.tail or ""))
            return
    if tag in ("steps", "steps-unordered", "substeps"):
        step_no = [0]
    if tag in ("step", "substep"):
        step_no = step_no or [0]
        step_no[0] += 1
        out.append(f"\nStep {step_no[0]}: ")
    elif tag in ("strow", "row", "property", "sthead"):
        cells = []
        for c in el:
            buf: list[str] = []
            _render(c, base, res, buf, depth + 1)
            cells.append(" ".join("".join(buf).split()))
        out.append("\n" + " | ".join(x for x in cells if x) + "\n")
        out.append(el.tail or "")
        return
    elif tag in BLOCK:
        out.append("\n")
    if el.text and tag not in ("table", "tgroup", "simpletable", "properties", "tbody", "thead"):
        out.append(el.text)
    for child in el:
        if _local(child.tag) in TOPIC_TYPES:   # nested topics are rendered as their own pages
            continue
        _render(child, base, res, out, depth + 1, step_no)
    if tag in BLOCK:
        out.append("\n")
    if el.tail:
        out.append(el.tail)


def _meta(el: Element, meta: dict[str, list[str]]) -> None:
    for m in el.iter():
        t = _local(m.tag)
        if t in ("prodname", "platform", "audience", "brand", "component"):
            v = (m.text or m.get("type") or "").strip()
            if v and v not in meta.setdefault(t, []):
                meta[t].append(v)
        elif t == "othermeta" and m.get("name"):
            v = (m.get("content") or "").strip()
            if v and v not in meta.setdefault(m.get("name"), []):
                meta[m.get("name")].append(v)
        elif t == "vrm" and m.get("version") and m.get("version") not in meta.setdefault("version", []):
            meta["version"].append(m.get("version"))


def _title(el: Element, res: _Resolver, base: Path) -> str:
    for c in el:
        if _local(c.tag) in ("title", "glossterm"):
            buf: list[str] = []
            _render(c, base, res, buf)
            return " ".join("".join(buf).split())
    return el.get("id") or "untitled"


def _topic_pages(topic: Element, path: Path, crumbs: list[str], res: _Resolver, doc: DitaDoc) -> None:
    ttype = _local(topic.tag)
    title = _title(topic, res, path)
    _meta(topic, doc.metadata)
    trail = " > ".join([*crumbs, title])
    if ttype == "glossentry":
        term = def_ = ""
        for c in topic.iter():
            if _local(c.tag) == "glossterm":
                term = " ".join("".join(c.itertext()).split())
            elif _local(c.tag) == "glossdef":
                buf: list[str] = []
                _render(c, path, res, buf)
                def_ = " ".join("".join(buf).split())
        if term:
            doc.glossary.append((term, def_))
            doc.pages.append(Page(None, f"[{trail}]  (glossary term)\n{term}: {def_}"))
            doc.topics += 1
        return
    buf: list[str] = []
    for c in topic:
        if _local(c.tag) in TOPIC_TYPES or _local(c.tag) == "title":
            continue
        _render(c, path, res, buf)
    body = re.sub(r"[ \t]+", " ", "".join(buf))
    body = re.sub(r"\n\s*\n+", "\n\n", body).strip()
    if body:
        doc.pages.append(Page(None, f"[{trail}]  ({ttype})\n{title}\n\n{body}"))
        doc.topics += 1
    for c in topic:  # nested topics
        if _local(c.tag) in TOPIC_TYPES:
            _topic_pages(c, path, [*crumbs, title], res, doc)


def _walk_map(node: Element, map_path: Path, crumbs: list[str], res: _Resolver, doc: DitaDoc,
              seen: set[Path], depth: int = 0) -> None:
    if depth > MAX_DEPTH * 4:
        return
    for el in node:
        tag = _local(el.tag)
        if tag in ("topicmeta", "title", "reltable", "keydef", "booktitle", "bookmeta"):
            if tag in ("topicmeta", "bookmeta"):
                _meta(el, doc.metadata)
            continue
        href, fmt, scope = el.get("href"), (el.get("format") or "dita"), el.get("scope")
        label = None
        for c in el:
            if _local(c.tag) == "topicmeta":
                for n in c.iter():
                    if _local(n.tag) == "navtitle" and (n.text or "").strip():
                        label = n.text.strip()
        if href and scope != "external" and not href.startswith(("http://", "https://")):
            target = (map_path.parent / href.split("#")[0]).resolve()
            if fmt == "ditamap" or tag == "mapref" or target.suffix.lower() in (".ditamap", ".bookmap"):
                sub = res.load(target)
                if sub is not None:
                    sub_title = next((" ".join("".join(t.itertext()).split()) for t in sub
                                      if _local(t.tag) == "title"), "")
                    _walk_map(sub, target, [*crumbs, sub_title] if sub_title else crumbs, res, doc, seen, depth + 1)
                continue
            if fmt in ("dita", "xml") and target not in seen:
                seen.add(target)
                root = res.find_by_ref(target, Path(href).name + ("#" + href.split("#")[1] if "#" in href else ""))
                if root is not None and _local(root.tag) in TOPIC_TYPES:
                    _topic_pages(root, target, crumbs, res, doc)
                    label = label or _title(root, res, target)
                elif root is not None and _local(root.tag) == "dita":   # <dita> wrapper with several topics
                    for t in root:
                        if _local(t.tag) in TOPIC_TYPES:
                            _topic_pages(t, target, crumbs, res, doc)
        elif el.get("keyref") and res.keys.get(el.get("keyref"), {}).get("href"):
            target = Path(res.keys[el.get("keyref")]["href"]).resolve()
            if target not in seen:
                seen.add(target)
                root = res.load(target)
                if root is not None and _local(root.tag) in TOPIC_TYPES:
                    _topic_pages(root, target, crumbs, res, doc)
                    label = label or _title(root, res, target)
        # children (nested topicrefs / chapters) get this entry as breadcrumb
        child_crumb = label or (el.get("navtitle") or "")
        if len(el):
            _walk_map(el, map_path, [*crumbs, child_crumb] if child_crumb else crumbs, res, doc, seen, depth + 1)


def parse_map(map_path: Path) -> tuple[DitaDoc, set[Path]]:
    """Parse a ditamap/bookmap and every topic it references. Returns (doc, referenced topic files)."""
    res = _Resolver()
    root = res.load(map_path)
    if root is None:
        raise ValueError(f"cannot parse map {map_path.name}: {res.unresolved[-1:]}")
    collect_keys(root, map_path.resolve(), res)
    doc = DitaDoc(title=_title(root, res, map_path) if _local(root.tag) != "bookmap"
                  else next((" ".join("".join(t.itertext()).split()) for t in root.iter()
                             if _local(t.tag) in ("mainbooktitle", "booktitle")), map_path.stem), pages=[])
    seen: set[Path] = set()
    for c in root:
        if _local(c.tag) == "topicmeta":
            _meta(c, doc.metadata)
    _walk_map(root, map_path.resolve(), [doc.title] if doc.title else [], res, doc, seen)
    doc.unresolved = res.unresolved
    return doc, seen


def parse_topic_file(path: Path) -> DitaDoc:
    res = _Resolver()
    root = res.load(path)
    if root is None:
        raise ValueError(f"cannot parse {path.name}: {res.unresolved[-1:]}")
    doc = DitaDoc(title=path.stem, pages=[])
    if _local(root.tag) in MAP_ROOTS:
        return parse_map(path)[0]
    topics = [root] if _local(root.tag) in TOPIC_TYPES else [t for t in root if _local(t.tag) in TOPIC_TYPES]
    for t in topics:
        _topic_pages(t, path.resolve(), [], res, doc)
    if topics:
        doc.title = _title(topics[0], res, path)
    doc.unresolved = res.unresolved
    return doc


def plan_folder(folder: Path, recursive: bool = True) -> tuple[list[Path], list[Path]]:
    """Return (maps, standalone_topics): topics referenced by any map are ingested via that map only."""
    pattern = "**/*" if recursive else "*"
    files = [p for p in folder.glob(pattern) if p.is_file() and not any(
        part.startswith(".") for part in p.relative_to(folder).parts)]
    maps = sorted(p for p in files if p.suffix.lower() in (".ditamap", ".bookmap"))
    referenced: set[Path] = set()
    # only top-level maps (not referenced by another map) become documents
    sub_maps: set[Path] = set()
    for m in maps:
        try:
            root = _parse(m)
        except Exception:
            continue
        for el in root.iter():
            href = el.get("href")
            if href and not href.startswith(("http://", "https://")):
                t = (m.parent / href.split("#")[0]).resolve()
                if t.suffix.lower() in (".ditamap", ".bookmap"):
                    sub_maps.add(t)
                else:
                    referenced.add(t)
    top_maps = [m for m in maps if m.resolve() not in sub_maps]
    topics = sorted(p for p in files if p.suffix.lower() in (".dita",) or (
        p.suffix.lower() == ".xml" and is_dita_file(p.name, p.read_bytes()[:2000])))
    standalone = [t for t in topics if t.resolve() not in referenced]
    return top_maps, standalone
