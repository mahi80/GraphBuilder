"""Cross-source term reconciliation for ontology induction.

When induction runs over many sources (e.g. one search index per product), the same concept comes back under
different names: "BOMLine" / "BomLines" / "BillOfMaterialsLine", "ECO" / "EngineeringChangeOrder". Instead of
proposing each spelling as its own class, the variants are grouped into *term families*:

  1. Deterministic normalization: case, separators (space, hyphen, underscore, CamelCase), plural -> singular
     (simple English rules that leave "process", "analysis", "status" alone) and a glossary of abbreviations
     ({"ECO": "Engineering change order"}). Names with the same normalized key form one family.
  2. Generic suffix: "CreditCard" / "CreditCardProduct" (one name is the other plus a generic word).
  3. Similarity: cosine similarity of name + description embeddings when the LLM provider has an embedding model,
     otherwise a conservative string similarity (fuzzy token Jaccard + difflib ratio).
  4. Optional LLM adjudication of borderline pairs (bounded number of calls, off by default).

Each family gets a canonical name (most support; ties: seen in more sources, written out rather than an
abbreviation, singular, shorter); the other spellings become aliases. Families are also matched against the existing
ontology (names, labels and aliases), so a variant of an existing class adds an alias instead of a duplicate.
Every merge records its reason and score, so a reviewer can accept, rename or split a family on apply.
"""

from __future__ import annotations

import difflib
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..llm.base import LLM
from ..ontology.model import ClassDef, Ontology, RelationDef

log = logging.getLogger(__name__)

EMBED_THRESHOLD = 0.88     # cosine similarity of name + description embeddings
STRING_THRESHOLD = 0.90    # string similarity fallback (offline); deliberately conservative
BORDERLINE = 0.08          # pairs this far below the threshold may go to the LLM (adjudicate > 0)
TOKEN_FUZZ = 0.90          # two words count as the same word in the string similarity (typos only)
MAX_EXISTING = 1000        # existing ontology terms compared by similarity (after a token prefilter)
GENERIC = {"product", "entity", "object", "info", "information", "details"}

# ── words ───────────────────────────────────────────────────────────────────
_WORD = re.compile(r"[A-Z]{2,}s(?![a-z])|[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
INVARIANT = {
    "alias", "analytics", "atlas", "bias", "canvas", "chassis", "dynamics", "economics", "electronics", "ethics",
    "graphics", "headquarters", "kinematics", "lens", "logistics", "mathematics", "means", "mechanics", "news",
    "physics", "series", "species", "statistics", "thermodynamics",
}
IRREGULAR = {
    "aliases": "alias", "analyses": "analysis", "appendices": "appendix", "atlases": "atlas", "axes": "axis",
    "biases": "bias", "bonuses": "bonus", "buses": "bus", "campuses": "campus", "canvases": "canvas",
    "children": "child", "criteria": "criterion", "diagnoses": "diagnosis", "gases": "gas", "halves": "half",
    "hypotheses": "hypothesis", "indices": "index", "lenses": "lens", "matrices": "matrix", "men": "man",
    "people": "person", "shelves": "shelf", "statuses": "status", "theses": "thesis", "vertices": "vertex",
    "viruses": "virus", "women": "woman",
}


def split_words(name: str) -> list[str]:
    """Lower-case words of a term in any spelling: "BOMLine", "bom_line", "Bill-of-materials line", "ECOs"."""
    return [w.lower() for w in _WORD.findall(name or "")]


def singular(word: str) -> str:
    """Simple English singular; leaves words that only look plural ("process", "analysis", "status") alone."""
    w = word.lower()
    if w in IRREGULAR:
        return IRREGULAR[w]
    if not w.endswith("s") or w in INVARIANT or len(w) <= 2:
        return w
    if len(w) == 3:  # "ids" -> "id", but not "gas", "bus", "has"
        return w if w[1] in "aeiou" else w[:-1]
    if w.endswith(("ss", "us", "is")):
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("sses", "xes", "ches", "shes", "zzes")):
        return w[:-2]
    return w[:-1]


class Glossary:
    """Abbreviation / synonym expansion on word sequences: {"ECO": "Engineering change order", "BOM item": "BOM
    line"}. Matching is case-, separator- and plural-insensitive; the longest key wins; no recursion."""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.entries: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        for k, v in (mapping or {}).items():
            key = tuple(singular(w) for w in split_words(str(k)))
            val = tuple(singular(w) for w in split_words(str(v)))
            if key and val and key != val:
                self.entries.append((key, val))
        self.entries.sort(key=lambda e: -len(e[0]))
        self.keys = {k for k, _ in self.entries}

    def __bool__(self) -> bool:
        return bool(self.entries)

    def expand(self, words: Iterable[str]) -> tuple[str, ...]:
        ws = list(words)
        out: list[str] = []
        i = 0
        while i < len(ws):
            for key, val in self.entries:
                if tuple(ws[i:i + len(key)]) == key:
                    out += val
                    i += len(key)
                    break
            else:
                out.append(ws[i])
                i += 1
        return tuple(out)


def load_glossary(path: str | Path, workspace: str = "") -> dict[str, str]:
    """A glossary file (YAML or JSON). Flat {"ECO": "Engineering change order"} applies to every workspace;
    {"*": {...}, "<workspace>": {...}} gives per-workspace entries on top of the shared ones."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        import yaml

        data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError(f"glossary {p.name} must be a mapping of term -> expansion")
    if any(isinstance(v, dict) for v in data.values()):
        out = {str(k): str(v) for k, v in (data.get("*") or {}).items()}
        out.update({str(k): str(v) for k, v in (data.get(workspace) or {}).items()})
        return out
    return {str(k): str(v) for k, v in data.items() if v is not None}


@dataclass(frozen=True)
class Norm:
    words: tuple[str, ...]      # singular words without glossary expansion
    expanded: tuple[str, ...]   # singular words with the glossary applied

    @property
    def base_key(self) -> str:
        return "".join(self.words)

    @property
    def key(self) -> str:
        return "".join(self.expanded)

    @property
    def phrase(self) -> str:
        return " ".join(self.expanded)


def normalize(name: str, glossary: Glossary | None = None) -> Norm:
    words = tuple(singular(w) for w in split_words(name))
    return Norm(words, glossary.expand(words) if glossary else words)


def string_similarity(a: Norm, b: Norm) -> float:
    """Offline similarity in [0, 1]: half fuzzy word Jaccard (typos count as the same word), half difflib ratio
    of the run-together names."""
    if a.key == b.key:
        return 1.0
    sa, sb = list(dict.fromkeys(a.expanded)), list(dict.fromkeys(b.expanded))
    if not sa or not sb:
        return 0.0
    used: set[int] = set()
    matched = 0
    for w in sa:
        for j, x in enumerate(sb):
            if j not in used and (w == x or (min(len(w), len(x)) >= 5
                                             and difflib.SequenceMatcher(None, w, x).ratio() >= TOKEN_FUZZ)):
                used.add(j)
                matched += 1
                break
    jac = matched / (len(sa) + len(sb) - matched)
    return round(0.5 * jac + 0.5 * difflib.SequenceMatcher(None, a.key, b.key).ratio(), 4)


def cosine(u: list[float], v: list[float]) -> float:
    dot = sum(x * y for x, y in zip(u, v, strict=False))
    nu, nv = math.sqrt(sum(x * x for x in u)), math.sqrt(sum(y * y for y in v))
    return round(dot / (nu * nv), 4) if nu and nv else 0.0


def generic_variant(a: Norm, b: Norm) -> bool:
    """One name is the other plus generic words only: "credit card" / "credit card product"."""
    sa, sb = set(a.expanded), set(b.expanded)
    return bool(sa and sb) and sa != sb and (sa <= sb or sb <= sa) and (sa ^ sb) <= GENERIC


# ── options and results ─────────────────────────────────────────────────────
@dataclass
class ReconcileOptions:
    enabled: bool = True
    similarity_threshold: float | None = None   # None: 0.88 for embeddings, 0.90 for the string fallback
    glossary: dict[str, str] = field(default_factory=dict)
    adjudicate: int = 0                          # max LLM calls for borderline pairs (0 = off)


@dataclass
class Observed:
    """One proposed term spelling, as collected over the induction rounds."""

    name: str
    rounds: set[int] = field(default_factory=set)
    sources: Counter = field(default_factory=Counter)
    votes: list[Any] = field(default_factory=list)    # ClassDef / RelationDef as proposed

    @property
    def support(self) -> int:
        return len(self.rounds)

    def best(self) -> Any:
        return max(self.votes, key=lambda v: len(v.description or ""))


@dataclass
class Member:
    name: str
    reason: str = "canonical"   # canonical | exact-normalized | glossary | generic-suffix | similarity | llm | alias
    score: float = 1.0
    obs: Observed | None = None


@dataclass
class Family:
    kind: str                   # class | relation
    members: list[Member]
    canonical: str = ""
    matches_existing: str | None = None
    domain: str | None = None   # relations: canonical class names
    range: str | None = None
    kept: bool = True
    note: str = ""

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.canonical}"

    @property
    def rounds(self) -> set[int]:
        return set().union(*(m.obs.rounds for m in self.members if m.obs))

    @property
    def sources(self) -> Counter:
        out: Counter = Counter()
        for m in self.members:
            if m.obs:
                out.update(m.obs.sources)
        return out

    @property
    def aliases(self) -> list[str]:
        return [m.name for m in self.members if m.name != self.canonical]

    def to_dict(self, definitions: Callable[[Member], dict] | None = None) -> dict[str, Any]:
        src = self.sources
        d: dict[str, Any] = {
            "id": self.id, "kind": self.kind, "canonical": self.canonical, "aliases": self.aliases,
            "matches_existing": self.matches_existing, "support": len(self.rounds),
            "sources": dict(src.most_common()), "source_count": len(src), "kept": self.kept,
            "members": [{"name": m.name, "support": m.obs.support if m.obs else 0,
                         "sources": dict(m.obs.sources.most_common()) if m.obs else {},
                         "reason": m.reason, "score": m.score,
                         **({"definition": definitions(m)} if definitions and m.obs else {})}
                        for m in self.members],
        }
        if self.kind == "relation":
            d["domain"], d["range"] = self.domain, self.range
        if self.note:
            d["note"] = self.note
        return d


class SameConcept(BaseModel):
    same: bool
    reason: str = ""


ADJUDICATE_SYSTEM = """You decide whether two ontology term names, found in different documentation sets, mean the
same concept (synonyms or spelling variants) or different concepts. Answer `same: true` only if one can replace the
other everywhere without changing meaning. A broader/narrower pair (e.g. Part / StandardPart) is NOT the same."""


class _Matcher:
    """Similarity of terms: embeddings when the provider has them, otherwise string similarity."""

    def __init__(self, llm: LLM | None, opts: ReconcileOptions, ws: str) -> None:
        self.llm, self.opts, self.ws = llm, opts, ws
        self.method = "string"
        self.vectors: dict[str, list[float]] = {}
        self.adjudications = 0
        self.llm_budget = max(0, opts.adjudicate)

    def prepare(self, texts: dict[str, str]) -> None:
        """Embed {id: text} once; any failure falls back to string similarity for the whole run."""
        if not texts or self.llm is None:
            return
        ids = list(texts)
        try:
            vecs: list[list[float]] = []
            for i in range(0, len(ids), 256):
                out = self.llm.embed([texts[k] for k in ids[i:i + 256]])
                if not out:
                    return
                vecs += out
        except Exception as e:  # embeddings are an optimisation; never fail induction over them
            log.warning("term reconciliation: embeddings unavailable (%s), using string similarity", str(e)[:200])
            return
        if len(vecs) == len(ids):
            self.vectors = dict(zip(ids, vecs, strict=True))
            self.method = "embedding"

    @property
    def threshold(self) -> float:
        if self.opts.similarity_threshold is not None:
            return self.opts.similarity_threshold
        return EMBED_THRESHOLD if self.method == "embedding" else STRING_THRESHOLD

    def score(self, a_id: str, a: Norm, b_id: str, b: Norm) -> float:
        if self.method == "embedding" and a_id in self.vectors and b_id in self.vectors:
            return cosine(self.vectors[a_id], self.vectors[b_id])
        return string_similarity(a, b)

    def adjudicate(self, a: str, a_desc: str, b: str, b_desc: str, kind: str) -> bool:
        if self.llm is None or self.adjudications >= self.llm_budget:
            return False
        self.adjudications += 1
        user = (f"Kind: ontology {kind}\nA: {a} — {a_desc[:300]}\nB: {b} — {b_desc[:300]}\n"
                "Are A and B the same concept?")
        try:
            return self.llm.structured(ADJUDICATE_SYSTEM, user, SameConcept, purpose="schema",
                                       workspace_id=self.ws, max_tokens=200).same
        except Exception as e:  # a failed call means "not proven the same"
            log.warning("term reconciliation: adjudication failed: %s", str(e)[:200])
            return False


def _pick_canonical(members: list[Member], glossary: Glossary) -> str:
    def rank(m: Member) -> tuple:
        o = m.obs
        n = normalize(m.name, glossary)
        abbreviated = n.words != n.expanded or (m.name.isupper() and len(m.name) > 1)
        plural = tuple(split_words(m.name)) != n.words
        return (-(o.support if o else 0), -(len(o.sources) if o else 0), abbreviated, plural, len(m.name), m.name)

    return min(members, key=rank).name


def _desc(o: Observed | None) -> str:
    return (o.best().description or "") if o and o.votes else ""


# ── classes ─────────────────────────────────────────────────────────────────
def _existing_terms(items: Iterable[Any]) -> dict[str, list[str]]:
    """Existing ontology term -> all its spellings (name, label, aliases)."""
    out: dict[str, list[str]] = {}
    for it in items:
        out[it.name] = [it.name, *([it.label] if getattr(it, "label", "") else []), *getattr(it, "aliases", [])]
    return out


def _group(observed: dict[str, Observed], glossary: Glossary, kind: str,
           extra_key: Callable[[str], tuple] | None = None) -> list[Family]:
    """Deterministic stage: one family per normalized key (plus `extra_key`, e.g. relation domain/range)."""
    buckets: dict[tuple, list[str]] = {}
    for name in sorted(observed, key=lambda n: (-observed[n].support, n)):
        k = (normalize(name, glossary).key, *(extra_key(name) if extra_key else ()))
        buckets.setdefault(k, []).append(name)
    fams: list[Family] = []
    for names in buckets.values():
        members = [Member(n, obs=observed[n]) for n in names]
        fam = Family(kind=kind, members=members)
        fam.canonical = _pick_canonical(members, glossary)
        cn = normalize(fam.canonical, glossary)
        for m in members:
            if m.name != fam.canonical:
                m.reason = "exact-normalized" if normalize(m.name, glossary).base_key == cn.base_key else "glossary"
        fams.append(fam)
    return fams


def _absorb(target: Family, other: Family, reason: str, score: float, glossary: Glossary) -> None:
    for m in other.members:
        m.reason, m.score = reason, score
    target.members += other.members
    if not target.matches_existing:
        target.canonical = _pick_canonical(target.members, glossary)
    for m in target.members:
        if m.name == target.canonical:
            m.reason, m.score = "canonical", 1.0
        elif m.reason == "canonical":
            m.reason, m.score = reason, score


def _match_and_cluster(fams: list[Family], existing: dict[str, list[str]], glossary: Glossary, matcher: _Matcher,
                       kind: str, existing_desc: dict[str, str], same_group: Callable[[Family, str | Family], bool],
                       ) -> list[Family]:
    """Match families to existing terms, then merge similar families. Greedy and seed-based (no chaining):
    a family joins the best earlier family (by its representative) whose similarity reaches the threshold."""
    ex_norms = {(e, sp): normalize(sp, glossary) for e, sps in existing.items() for sp in sps}
    # 1) exact / glossary / alias match against the existing ontology
    for f in fams:
        keys = {normalize(m.name, glossary).key for m in f.members}
        hit = next(((e, sp) for (e, sp), n in ex_norms.items() if n.key in keys and same_group(f, e)), None)
        if hit:
            e, sp = hit
            f.matches_existing, f.canonical = e, e
            for m in f.members:
                if m.name != e:
                    same = normalize(m.name, glossary).base_key == normalize(sp, glossary).base_key
                    m.reason = ("exact-normalized" if sp == e else "alias") if same else "glossary"
                    m.score = 1.0
    # 2) generic suffix between new families (keeps the long-standing "CreditCard"/"CreditCardProduct" merge)
    out: list[Family] = []
    for f in sorted(fams, key=lambda x: (x.matches_existing is None, -len(x.rounds), x.canonical)):
        fn = normalize(f.canonical, glossary)
        tgt = None if f.matches_existing else next(
            (g for g in out if same_group(f, g) and generic_variant(fn, normalize(g.canonical, glossary))), None)
        if tgt is not None:
            _absorb(tgt, f, "generic-suffix", 1.0, glossary)
        else:
            out.append(f)
    # 3) similarity (embeddings or strings) against existing terms and earlier families
    pending = [f for f in out if not f.matches_existing]
    words = {w for f in pending for m in f.members for w in normalize(m.name, glossary).expanded}
    stems = {w[:4] for w in words}
    ex_by_term: dict[str, list[Norm]] = {}
    for (e, _), n in ex_norms.items():
        ex_by_term.setdefault(e, []).append(n)
    # string similarity needs a shared word (stem); embeddings also see synonyms, so compare with all existing
    # terms unless the ontology is large (e.g. FIBO)
    ex_close = [e for e, ns in ex_by_term.items()
                if any(w in words or w[:4] in stems for n in ns for w in n.expanded)][:MAX_EXISTING]
    ex_candidates = list(ex_by_term) if len(ex_by_term) <= MAX_EXISTING else ex_close
    fkey = {id(f): f"f{i}" for i, f in enumerate(pending)}
    texts: dict[str, str] = {}
    for f in pending:
        d = _desc(f.members[0].obs)[:200]
        texts[fkey[id(f)]] = normalize(f.canonical, glossary).phrase + (f": {d}" if d else "")
    for e in ex_candidates:
        d = existing_desc.get(e, "")[:200]
        texts[f"e:{e}"] = normalize(e, glossary).phrase + (f": {d}" if d else "")
    if pending:
        matcher.prepare(texts)
    if matcher.method != "embedding":
        ex_candidates = ex_close
    thr = matcher.threshold
    result: list[Family] = [f for f in out if f.matches_existing]
    for f in sorted(pending, key=lambda x: (-len(x.rounds), x.canonical)):
        fn = normalize(f.canonical, glossary)
        best: tuple[float, Any] = (0.0, None)
        for e in ex_candidates:
            if same_group(f, e):
                sc = max(matcher.score(fkey[id(f)], fn, f"e:{e}", n) for n in ex_by_term[e])
                if sc > best[0]:
                    best = (sc, e)
        for g in result:
            if not g.matches_existing and same_group(f, g):
                sc = matcher.score(fkey[id(f)], fn, fkey[id(g)], normalize(g.canonical, glossary))
                if sc > best[0]:
                    best = (sc, g)
        sc, tgt = best
        reason = "similarity"
        if tgt is not None and sc < thr and sc >= thr - BORDERLINE:
            tname = tgt if isinstance(tgt, str) else tgt.canonical
            tdesc = existing_desc.get(tgt, "") if isinstance(tgt, str) else _desc(tgt.members[0].obs)
            if matcher.adjudicate(f.canonical, _desc(f.members[0].obs), tname, tdesc, kind):
                reason = "llm"
            else:
                tgt = None
        elif sc < thr:
            tgt = None
        if tgt is None:
            result.append(f)
        elif isinstance(tgt, str):
            f.matches_existing, f.canonical = tgt, tgt
            for m in f.members:
                if m.name != tgt:
                    m.reason, m.score = reason, sc
            result.append(f)
        else:
            _absorb(tgt, f, reason, sc, glossary)
    # one family per existing term
    by_existing: dict[str, Family] = {}
    final: list[Family] = []
    for f in result:
        if f.matches_existing and f.matches_existing in by_existing:
            by_existing[f.matches_existing].members += [m for m in f.members if m.name != f.matches_existing]
            continue
        if f.matches_existing:
            by_existing[f.matches_existing] = f
        final.append(f)
    return final


@dataclass
class Reconciliation:
    class_map: dict[str, str] = field(default_factory=dict)     # every proposed class name -> target name
    relation_map: dict[str, str] = field(default_factory=dict)  # every proposed relation name -> target name
    class_families: list[Family] = field(default_factory=list)
    relation_families: list[Family] = field(default_factory=list)
    method: str = "string"
    threshold: float = STRING_THRESHOLD
    adjudications: int = 0


def reconcile_classes(observed: dict[str, Observed], onto: Ontology, opts: ReconcileOptions,
                      llm: LLM | None = None, ws: str = "", matcher: _Matcher | None = None,
                      ) -> tuple[dict[str, str], list[Family], _Matcher]:
    glossary = Glossary(opts.glossary)
    matcher = matcher or _Matcher(llm, opts, ws)
    fams = _group(observed, glossary, "class")
    fams = _match_and_cluster(fams, _existing_terms(onto.classes), glossary, matcher, "class",
                              {c.name: c.description for c in onto.classes}, lambda f, g: True)
    cmap = {m.name: f.canonical for f in fams for m in f.members}
    return cmap, fams, matcher


def reconcile_relations(observed: dict[str, Observed], onto: Ontology, opts: ReconcileOptions,
                        ends: dict[str, tuple[str | None, str | None]], matcher: _Matcher,
                        ) -> tuple[dict[str, str], list[Family]]:
    """Relations merge only when their (canonical) domain and range agree; `ends` = name -> (domain, range)."""
    glossary = Glossary(opts.glossary)
    fams = _group(observed, glossary, "relation", extra_key=lambda n: ends.get(n, (None, None)))
    for f in fams:
        f.domain, f.range = ends.get(f.members[0].name, (None, None))
    ex = {r.name: r for r in onto.relations}

    def compatible(a: str | None, b: str) -> bool:
        return bool(a) and (a == b or onto.is_a(a, b) or onto.is_a(b, a))

    def same_group(f: Family, g: str | Family) -> bool:
        if isinstance(g, str):
            r = ex[g]
            return compatible(f.domain, r.domain) and compatible(f.range, r.range)
        return (f.domain, f.range) == (g.domain, g.range)

    fams = _match_and_cluster(fams, _existing_terms(onto.relations), glossary, matcher, "relation",
                              {r.name: r.description for r in onto.relations}, same_group)
    rmap = {m.name: f.canonical for f in fams for m in f.members}
    return rmap, fams


def attribute_sources(name: str, texts: list[tuple[str, list[str]]], glossary: Glossary) -> Counter:
    """Which sources a proposed term came from: the sources of the round's chunks that mention it (any spelling),
    or of all the round's chunks when none does."""
    n = normalize(name, glossary)
    forms = {tuple(split_words(name)), n.words, n.expanded, (n.base_key,)}
    pats = [re.compile(r"\b" + r"\s+".join(re.escape(w) + r"(?:e?s)?" for w in f) + r"\b")
            for f in forms if f and len("".join(f)) >= 3]
    out: Counter = Counter()
    hit = False
    for text, srcs in texts:
        flat = re.sub(r"[-_/]+", " ", text.lower())
        if any(p.search(flat) for p in pats):
            out.update(set(srcs))
            hit = True
    if not hit:
        for _, srcs in texts:
            out.update(set(srcs))
    return out


# ── applying a reviewed proposal ────────────────────────────────────────────
def _rename(d: dict, cmap: dict[str, str], kind: str) -> dict:
    d = dict(d)
    if kind == "class":
        if d.get("parent"):
            d["parent"] = cmap.get(d["parent"], d["parent"])
    else:
        d["domain"], d["range"] = cmap.get(d["domain"], d["domain"]), cmap.get(d["range"], d["range"])
    return d


def apply_selection(cur: Ontology, result: dict[str, Any], classes: list[str], relations: list[str],
                    decisions: list[dict[str, Any]] | None = None) -> Ontology:
    """The current ontology plus the selected proposal items, with per-family decisions applied.

    decisions: [{"id": "class:BomLine", "action": "merge" | "rename" | "split", "name": "NewName",
                 "members": ["BOMItem"]}]. merge (default) adds the family as proposed (or, for a family that
    matches an existing term, adds its spellings as aliases of that term); rename gives the canonical a new name
    (the old one becomes an alias); split applies the listed members (default: all variants) as separate terms.
    Without decisions this is exactly the old behaviour: the named classes/relations are added as proposed."""
    raw = result.get("proposal") or {}
    fams = {f["id"]: f for f in result.get("families") or []}
    pool = {"class": {c["name"]: c for c in raw.get("classes", [])},
            "relation": {r["name"]: r for r in raw.get("relations", [])}}
    sel: dict[str, dict[str, dict]] = {
        "class": {n: dict(c) for n, c in pool["class"].items() if n in set(classes)},
        "relation": {n: dict(r) for n, r in pool["relation"].items() if n in set(relations)},
    }
    aliases: dict[str, dict[str, list[str]]] = {"class": {}, "relation": {}}
    renames: dict[str, str] = {}
    for d in decisions or []:
        f = fams.get(d.get("id", ""))
        if f is None:
            raise ValueError(f"unknown family '{d.get('id')}'")
        kind, canon, action = f["kind"], f["canonical"], d.get("action") or "merge"
        defs = {m["name"]: m.get("definition") or {"name": m["name"]} for m in f["members"]}
        variants = [m["name"] for m in f["members"] if m["name"] != canon]
        chosen = [m for m in (d.get("members") or variants) if m in variants]
        if d.get("members") and len(chosen) != len(set(d["members"])):
            raise ValueError(f"family '{f['id']}': split members must be variants of the family")
        if action == "rename" and not d.get("name"):
            raise ValueError(f"family '{f['id']}': rename needs a name")
        if f.get("matches_existing"):
            if action == "rename":
                raise ValueError(f"family '{f['id']}' matches the existing {kind} '{canon}'; rename it in the "
                                 "ontology editor instead")
            if action == "merge":
                aliases[kind].setdefault(canon, []).extend(variants)
            else:  # split: the variants become terms of their own
                for m in chosen:
                    sel[kind][m] = {**defs[m], "name": m, "aliases": []}
            continue
        item = dict(sel[kind].get(canon) or pool[kind].get(canon) or {**defs.get(canon, {}), "name": canon})
        item.setdefault("aliases", variants)
        if action == "split":
            item["aliases"] = [a for a in item.get("aliases", []) if a not in chosen]
            for m in chosen:
                sel[kind][m] = {**defs[m], "name": m, "aliases": []}
        elif action == "rename":
            new = d["name"]
            item["aliases"] = [a for a in dict.fromkeys([canon, *item.get("aliases", [])]) if a != new]
            item["name"] = new
            sel[kind].pop(canon, None)
            if kind == "class":
                renames[canon] = new
            canon = new
        sel[kind][canon] = item
    cls = [_rename(c, renames, "class") for c in sel["class"].values()]
    rels = [_rename(r, renames, "relation") for r in sel["relation"].values()]

    def with_aliases(items: list, kind: str) -> list[dict]:
        out = []
        for it in items:
            d = it.model_dump()
            extra = aliases[kind].get(it.name)
            if extra:
                d["aliases"] = [a for a in dict.fromkeys([*d.get("aliases", []), *extra]) if a != it.name]
            out.append(d)
        return out

    return Ontology.model_validate({
        "classes": [*with_aliases(cur.classes, "class"), *cls],
        "relations": [*with_aliases(cur.relations, "relation"), *rels],
        "name": cur.name, "namespace": cur.namespace, "description": cur.description,
    })


def member_definition(kind: str, cmap: dict[str, str]) -> Callable[[Member], dict]:
    """The member's own definition (references rewritten to canonical classes), used when a reviewer splits."""

    def fn(m: Member) -> dict:
        v = m.obs.best()
        if kind == "class":
            assert isinstance(v, ClassDef)
            parent = cmap.get(v.parent, v.parent) if v.parent else None
            return {"name": m.name, "description": v.description, "parent": parent if parent != m.name else None,
                    "properties": [p.model_dump() for p in v.properties]}
        assert isinstance(v, RelationDef)
        return {"name": m.name, "description": v.description, "view": v.view,
                "domain": cmap.get(v.domain, v.domain), "range": cmap.get(v.range, v.range)}

    return fn
