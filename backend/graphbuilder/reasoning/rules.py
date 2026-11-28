"""Axioms -> rules, and a semi-naive forward-chaining engine over (source, relation, target) facts.

Every rule has a path body and one head:

    transitive r            r . r        => r
    chain [r1 .. rk] of r   r1 . .. . rk => r      (k = 2..4)
    symmetric r             r            => r      (ends swapped)
    inverse r / q           r            => q      (ends swapped; both directions)
    sub-relation r of p     r            => p

The engine is pure (no store, no database): the service feeds it the asserted facts and writes the result.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ..ontology.model import AxiomFinding, Ontology

Fact = tuple[str, str, str]          # (source node id, relation, target node id)
LETTERS = "ABCDE"


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str                        # transitive|chain|symmetric|inverse|sub_relation
    body: tuple[str, ...]            # relations along a path
    head: str
    swap: bool = False               # head runs from the end of the path back to its start

    @property
    def text(self) -> str:
        """Plain language, e.g. 'if A partOf B and B partOf C then A partOf C'."""
        parts = [f"{LETTERS[i]} {rel} {LETTERS[i + 1]}" for i, rel in enumerate(self.body)]
        first, last = LETTERS[0], LETTERS[len(self.body)]
        head = f"{last} {self.head} {first}" if self.swap else f"{first} {self.head} {last}"
        return f"if {' and '.join(parts)} then {head}"

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "relation": self.head, "body": list(self.body), "head": self.head,
                "text": self.text}


def compile_rules(onto: Ontology) -> list[Rule]:
    """One rule per axiom of the ontology, in a stable order. Axioms that name unknown relations are skipped."""
    known = {r.name for r in onto.relations}
    rules: dict[str, Rule] = {}

    def add(rule: Rule) -> None:
        if all(b in known for b in rule.body) and rule.head in known:
            rules.setdefault(rule.id, rule)

    for r in onto.relations:
        if r.transitive:
            add(Rule(f"transitive:{r.name}", "transitive", (r.name, r.name), r.name))
        if r.symmetric:
            add(Rule(f"symmetric:{r.name}", "symmetric", (r.name,), r.name, swap=True))
        if r.inverse_of and r.inverse_of != r.name:
            add(Rule(f"inverse:{r.name}:{r.inverse_of}", "inverse", (r.name,), r.inverse_of, swap=True))
            add(Rule(f"inverse:{r.inverse_of}:{r.name}", "inverse", (r.inverse_of,), r.name, swap=True))
        elif r.inverse_of == r.name:       # a relation that is its own inverse is symmetric
            add(Rule(f"symmetric:{r.name}", "symmetric", (r.name,), r.name, swap=True))
        if r.sub_relation_of and r.sub_relation_of != r.name:
            add(Rule(f"sub:{r.name}:{r.sub_relation_of}", "sub_relation", (r.name,), r.sub_relation_of))
        for chain in r.chain:
            if 2 <= len(chain) <= 4:
                add(Rule(f"chain:{r.name}:{'.'.join(chain)}", "chain", tuple(chain), r.name))
    return list(rules.values())


def check_ontology(onto: Ontology) -> list[AxiomFinding]:
    """Ontology self-consistency (see `ontology.model.axiom_findings`)."""
    return onto.consistency()


@dataclass
class Derivation:
    fact: Fact
    rule: str
    support: tuple[Fact, ...]


@dataclass
class Blocked:
    fact: Fact
    rule: str
    support: tuple[Fact, ...]
    reason: str


@dataclass
class ChainResult:
    derived: dict[Fact, Derivation] = field(default_factory=dict)
    blocked: dict[Fact, Blocked] = field(default_factory=dict)
    rounds: int = 0
    capped: str | None = None        # None | "max_derived" | "max_rounds"
    self_loops_skipped: int = 0


class _Index:
    def __init__(self) -> None:
        self.out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.inn: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def add(self, f: Fact) -> None:
        self.out[f[1]][f[0]].add(f[2])
        self.inn[f[1]][f[2]].add(f[0])


def _matches(rule: Rule, pos: int, fact: Fact, idx: _Index) -> Iterable[tuple[Fact, tuple[Fact, ...]]]:
    """Every instance of the rule body that uses `fact` at position `pos` (joined against all known facts)."""
    paths: list[tuple[Fact, ...]] = [(fact,)]
    for i in range(pos - 1, -1, -1):             # grow to the left
        rel = rule.body[i]
        paths = [((s, rel, p[0][0]), *p) for p in paths for s in sorted(idx.inn[rel].get(p[0][0], ()))]
    for i in range(pos + 1, len(rule.body)):     # grow to the right
        rel = rule.body[i]
        paths = [(*p, (p[-1][2], rel, t)) for p in paths for t in sorted(idx.out[rel].get(p[-1][2], ()))]
    for p in paths:
        start, end = p[0][0], p[-1][2]
        yield ((end, rule.head, start) if rule.swap else (start, rule.head, end)), p


def forward_chain(asserted: Iterable[Fact], rules: list[Rule], *, max_derived: int = 50_000, max_rounds: int = 50,
                  blocker: Callable[[Fact], str | None] | None = None) -> ChainResult:
    """Derive everything the rules entail from the asserted facts, to a fixpoint.

    Semi-naive: each round joins only the facts that are new since the previous round against everything known.
    Asserted facts are never re-derived. A candidate fact for which `blocker` returns a reason (it contradicts an
    asserted fact) is recorded in `blocked` and takes no part in further derivation. Self-loops (A r A) are never
    derived. Stops with `capped` set when `max_derived` facts or `max_rounds` rounds are reached.
    """
    res = ChainResult()
    by_body: dict[str, list[tuple[Rule, int]]] = defaultdict(list)
    for rule in rules:
        for pos, rel in enumerate(rule.body):
            by_body[rel].append((rule, pos))
    idx = _Index()
    known: set[Fact] = set()
    loops: set[Fact] = set()
    for f in asserted:
        if f not in known:
            known.add(f)
            idx.add(f)
    delta = sorted(known)
    while delta:
        if res.rounds >= max_rounds:
            res.capped = "max_rounds"
            break
        res.rounds += 1
        new: list[Fact] = []
        for fact in delta:
            for rule, pos in by_body.get(fact[1], ()):
                for head, support in _matches(rule, pos, fact, idx):
                    if head in known or head in res.blocked:
                        continue
                    if head[0] == head[2]:
                        loops.add(head)
                        res.self_loops_skipped = len(loops)
                        continue
                    reason = blocker(head) if blocker else None
                    if reason:
                        res.blocked[head] = Blocked(head, rule.id, support, reason)
                        continue
                    if len(res.derived) >= max_derived:
                        res.capped = "max_derived"
                        return res
                    known.add(head)
                    idx.add(head)
                    res.derived[head] = Derivation(head, rule.id, support)
                    new.append(head)
        delta = new
    return res
