"""Cross-source term reconciliation in ontology induction: normalization, glossary, similarity, families,
matching the existing ontology, reviewer decisions on apply, API / CLI / auto-apply."""

import json

import pytest

from graphbuilder import cli, jobs
from graphbuilder.config import get_settings
from graphbuilder.db import Chunk, Document, ExternalChunk, session_scope
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.ontology.export import owl_turtle
from graphbuilder.ontology.importer import import_files
from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.pipeline.induce import chunk_sources
from graphbuilder.pipeline.reconcile import (
    Glossary,
    Observed,
    ReconcileOptions,
    _Matcher,
    apply_selection,
    attribute_sources,
    cosine,
    generic_variant,
    load_glossary,
    normalize,
    reconcile_classes,
    reconcile_relations,
    singular,
    split_words,
    string_similarity,
)

GLOSSARY = {"BOM": "Bill of materials", "ECO": "Engineering change order"}


# ── words ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("word,expected", [
    ("process", "process"), ("processes", "process"), ("analysis", "analysis"), ("analyses", "analysis"),
    ("status", "status"), ("statuses", "status"), ("series", "series"), ("physics", "physics"),
    ("parts", "part"), ("assemblies", "assembly"), ("boxes", "box"), ("patches", "patch"), ("sizes", "size"),
    ("classes", "class"), ("addresses", "address"), ("properties", "property"), ("ids", "id"), ("gas", "gas"),
    ("bus", "bus"), ("has", "has"), ("lens", "lens"), ("people", "person"), ("criteria", "criterion"),
    ("axis", "axis"), ("item", "item"), ("ecos", "eco"), ("us", "us"), ("changes", "change"),
])
def test_singular_keeps_words_that_only_look_plural(word, expected):
    assert singular(word) == expected


def test_split_words_handles_every_spelling():
    assert split_words("BOMLine") == ["bom", "line"]
    assert split_words("bom_line") == ["bom", "line"]
    assert split_words("Bill-of-materials line") == ["bill", "of", "materials", "line"]
    assert split_words("ECOs") == ["ecos"]
    assert split_words("ItemRevision") == ["item", "revision"]
    assert split_words("ECOStatus") == ["eco", "status"]


def test_normalization_and_glossary_expansion():
    g = Glossary(GLOSSARY)
    keys = {normalize(n).key for n in ("BOMLines", "bom-line", "BomLine", "BOM_LINE")}
    assert keys == {"bomline"}
    assert normalize("BOMLine", g).key == normalize("BillOfMaterialsLine", g).key == normalize("BillOfMaterialLines").key
    assert normalize("ECOs", g).phrase == "engineering change order"
    assert normalize("ECO", g).words == ("eco",)   # the unexpanded form is kept for the merge reason
    assert normalize("ProcessStatus").key == "processstatus"
    # longest key wins; synonyms work as well as abbreviations; empty / identity entries are ignored
    g2 = Glossary({"BOM": "Bill of materials", "BOM item": "BOM line", "": "x", "Part": "Parts"})
    assert normalize("BOMItem", g2).phrase == "bom line"
    assert normalize("BOMHeader", g2).phrase == "bill of material header"
    assert len(g2.entries) == 2 and bool(g2) and not Glossary()


def test_load_glossary_files(tmp_path):
    flat = tmp_path / "g.yaml"
    flat.write_text("ECO: Engineering change order\nBOM: Bill of materials\nX:\n")
    assert load_glossary(flat) == GLOSSARY
    per_ws = tmp_path / "g.json"
    per_ws.write_text(json.dumps({"*": {"BOM": "Bill of materials"}, "plm": {"ECO": "Engineering change order"},
                                  "cad": {"ECO": "Engineering change object"}}))
    assert load_glossary(per_ws, "plm") == GLOSSARY
    assert load_glossary(per_ws, "other") == {"BOM": "Bill of materials"}
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a list\n")
    with pytest.raises(ValueError):
        load_glossary(bad)
    empty = tmp_path / "empty.yaml"
    empty.write_text("")
    assert load_glossary(empty) == {}


def test_string_similarity_is_conservative():
    def sim(a, b):
        return string_similarity(normalize(a), normalize(b))

    assert sim("Assembly", "Assembley") >= 0.9                       # typo
    assert sim("ProcessPlan", "ProcessPlant") < 0.9                  # different words
    assert sim("EngineeringChangeOrder", "EngineeringChangeRequest") < 0.9
    assert sim("Part", "Port") < 0.9
    assert sim("WorkOrder", "WorkOrders") == 1.0
    assert string_similarity(normalize(""), normalize("Part")) == 0.0
    assert cosine([1, 0], [0, 0]) == 0.0 and cosine([1, 1], [1, 1]) == 1.0
    assert generic_variant(normalize("CreditCard"), normalize("CreditCardProduct"))
    assert not generic_variant(normalize("Part"), normalize("PartType"))


# ── families ────────────────────────────────────────────────────────────────
def obs(name, rounds=(0,), sources=None, description="", parent=None, kind="class", domain="A", range_="B"):
    o = Observed(name, rounds=set(rounds))
    o.sources.update(sources or {})
    if kind == "class":
        o.votes.append(ClassDef(name=name, description=description, parent=parent))
    else:
        o.votes.append(RelationDef(name=name, domain=domain, range=range_, description=description))
    return o


def observed(*items):
    return {o.name: o for o in items}


def fam(fams, name):
    return next(f for f in fams if any(m.name == name for m in f.members))


def test_deterministic_families_and_canonical_choice():
    seen = observed(
        obs("BOMLine", rounds=(0, 1, 2), sources={"plm": 3}),
        obs("BomLines", rounds=(3,), sources={"cad": 1}),
        obs("BillOfMaterialsLine", rounds=(4,), sources={"nx": 1}),
        obs("ECO", rounds=(0,), sources={"plm": 1}),
        obs("EngineeringChangeOrder", rounds=(1,), sources={"plm": 1}),
        obs("Eco", rounds=(2,), sources={"plm": 1}),
        obs("CreditCard", rounds=(0, 1)), obs("CreditCardProduct", rounds=(2,)),
        obs("Part", rounds=(0,)), obs("PartType", rounds=(1,)),
    )
    cmap, fams, m = reconcile_classes(seen, Ontology(), ReconcileOptions(glossary=GLOSSARY))
    bom = fam(fams, "BOMLine")
    assert bom.canonical == "BOMLine" and len(bom.rounds) == 5
    assert {x.name: x.reason for x in bom.members} == {"BOMLine": "canonical", "BomLines": "exact-normalized",
                                                       "BillOfMaterialsLine": "glossary"}
    assert dict(bom.sources) == {"plm": 3, "cad": 1, "nx": 1}
    d = bom.to_dict()
    assert d["id"] == "class:BOMLine" and d["source_count"] == 3 and set(d["aliases"]) == {"BomLines", "BillOfMaterialsLine"}
    # equal support and sources: the written-out name wins over the abbreviations
    assert fam(fams, "ECO").canonical == "EngineeringChangeOrder"
    assert cmap["ECO"] == cmap["Eco"] == "EngineeringChangeOrder"
    assert cmap["CreditCardProduct"] == "CreditCard" and fam(fams, "CreditCardProduct").members[1].reason == "generic-suffix"
    assert cmap["PartType"] == "PartType"   # "type" is not generic in reconcile mode
    assert m.method == "string"


def test_without_glossary_abbreviations_stay_apart():
    seen = observed(obs("ECO"), obs("EngineeringChangeOrder", rounds=(1,)))
    cmap, _, _ = reconcile_classes(seen, Ontology(), ReconcileOptions())
    assert cmap == {"ECO": "ECO", "EngineeringChangeOrder": "EngineeringChangeOrder"}


def embedder(table):
    def fn(texts):
        return [table.get(t.split(":")[0], [0.0, 0.0, 1.0]) for t in texts]
    return fn


VEC = {"bom line": [1.0, 0.0, 0.0], "bom item": [0.95, 0.31, 0.0], "bom header": [0.6, 0.8, 0.0],
       "part": [0.0, 1.0, 0.0], "item": [0.05, 0.99, 0.0], "drawing": [0.0, 0.0, 1.0]}


def test_similarity_clustering_with_embeddings():
    llm = FakeLLM(embedder=embedder(VEC))
    seen = observed(obs("BomLine", rounds=(0, 1)), obs("BomItem", rounds=(2,)), obs("BomHeader", rounds=(3,)))
    cmap, fams, m = reconcile_classes(seen, Ontology(), ReconcileOptions(), llm)
    assert m.method == "embedding" and m.threshold == 0.88
    assert cmap["BomItem"] == "BomLine" and cmap["BomHeader"] == "BomHeader"
    item = next(x for x in fam(fams, "BomItem").members if x.name == "BomItem")
    assert item.reason == "similarity" and 0.88 <= item.score < 1
    # a stricter threshold keeps them apart
    cmap, _, _ = reconcile_classes(seen, Ontology(), ReconcileOptions(similarity_threshold=0.99), llm)
    assert cmap["BomItem"] == "BomItem"


def test_borderline_pairs_go_to_the_llm_when_allowed():
    calls = []

    def verdict(system, user):
        calls.append(user)
        return {"same": "BomHeader" in user, "reason": "test"}

    llm = FakeLLM({"SameConcept": verdict}, embedder=embedder({**VEC, "bom header": [0.82, 0.57, 0.0]}))
    seen = observed(obs("BomLine", rounds=(0, 1)), obs("BomHeader", rounds=(3,)))
    cmap, fams, m = reconcile_classes(seen, Ontology(), ReconcileOptions(adjudicate=0), llm)
    assert cmap["BomHeader"] == "BomHeader" and not calls          # off by default
    cmap, fams, m = reconcile_classes(seen, Ontology(), ReconcileOptions(adjudicate=3), llm)
    assert cmap["BomHeader"] == "BomLine" and m.adjudications == 1 and len(calls) == 1
    assert next(x for x in fam(fams, "BomHeader").members if x.name == "BomHeader").reason == "llm"
    # a failing call counts as "not the same"
    broken = FakeLLM(embedder=embedder({**VEC, "bom header": [0.82, 0.57, 0.0]}))
    cmap, _, m = reconcile_classes(seen, Ontology(), ReconcileOptions(adjudicate=1), broken)
    assert cmap["BomHeader"] == "BomHeader" and m.adjudications == 1
    assert _Matcher(None, ReconcileOptions(adjudicate=5), "").adjudicate("A", "", "B", "", "class") is False


def test_embedding_failures_fall_back_to_strings():
    def boom(texts):
        raise RuntimeError("embedding endpoint down")

    seen = observed(obs("Assembly", rounds=(0, 1)), obs("Assembley"))
    for llm in (FakeLLM(embedder=boom), FakeLLM(), FakeLLM(embedder=lambda t: [[1.0]])):
        cmap, fams, m = reconcile_classes(seen, Ontology(), ReconcileOptions(), llm)
        assert m.method == "string" and m.threshold == 0.9
        assert cmap["Assembley"] == "Assembly"
        assert fam(fams, "Assembley").members[1].reason == "similarity"


EXISTING = Ontology(classes=[
    ClassDef(name="Part", description="A manufactured item"),
    ClassDef(name="ChangeNotice", label="Engineering change notice", aliases=["ECN"]),
    ClassDef(name="Assembly", parent="Part"),
], relations=[RelationDef(name="hasComponent", domain="Assembly", range="Part", aliases=["containsPart"])])


def test_matching_the_existing_ontology():
    seen = observed(obs("Parts"), obs("EngineeringChangeNotice", rounds=(1,)), obs("ECN", rounds=(2,)),
                    obs("Assemblys", rounds=(3,)), obs("Drawing", rounds=(4,)))
    cmap, fams, _ = reconcile_classes(seen, EXISTING, ReconcileOptions())
    assert cmap["Parts"] == "Part" and cmap["EngineeringChangeNotice"] == "ChangeNotice" and cmap["ECN"] == "ChangeNotice"
    cn = fam(fams, "ECN")
    assert cn.matches_existing == "ChangeNotice" and {x.reason for x in cn.members} == {"alias"}
    assert len([f for f in fams if f.matches_existing == "ChangeNotice"]) == 1
    assert fam(fams, "Parts").members[0].reason == "exact-normalized"
    assert cmap["Drawing"] == "Drawing"
    # a glossary hit against an existing name
    cmap, fams, _ = reconcile_classes(observed(obs("PN")), EXISTING, ReconcileOptions(glossary={"PN": "Part"}))
    assert cmap["PN"] == "Part" and fam(fams, "PN").members[0].reason == "glossary"
    # similarity against an existing class (embeddings)
    cmap, fams, _ = reconcile_classes(observed(obs("Item")), EXISTING, ReconcileOptions(), FakeLLM(embedder=embedder(VEC)))
    assert cmap["Item"] == "Part" and fam(fams, "Item").members[0].reason == "similarity"


def test_relations_merge_only_with_the_same_ends():
    seen = observed(obs("hasBomLine", kind="relation", rounds=(0, 1)), obs("hasBOMLines", kind="relation", rounds=(2,)),
                    obs("hasBomLineX", kind="relation"), obs("containsParts", kind="relation", rounds=(3,)),
                    obs("usesPart", kind="relation", rounds=(4,)))
    ends = {"hasBomLine": ("Assembly", "BomLine"), "hasBOMLines": ("Assembly", "BomLine"),
            "hasBomLineX": ("Part", "BomLine"), "containsParts": ("Assembly", "Part"), "usesPart": ("Drawing", "Part")}
    m = _Matcher(None, ReconcileOptions(), "")
    rmap, fams = reconcile_relations(seen, EXISTING, ReconcileOptions(), ends, m)
    assert rmap["hasBOMLines"] == "hasBomLine" and rmap["hasBomLineX"] == "hasBomLineX"
    f = fam(fams, "hasBOMLines")
    assert (f.domain, f.range) == ("Assembly", "BomLine") and f.to_dict()["domain"] == "Assembly"
    assert rmap["containsParts"] == "hasComponent"              # alias of an existing relation, compatible ends
    assert fam(fams, "containsParts").matches_existing == "hasComponent"
    assert rmap["usesPart"] == "usesPart"


def test_source_attribution():
    g = Glossary(GLOSSARY)
    texts = [("Each BOM-line references a part.", ["plm"]), ("The bill of materials line ...", ["nx", "cad"]),
             ("Drawings only.", ["drw"])]
    assert attribute_sources("BOMLine", texts, g) == {"plm": 1, "nx": 1, "cad": 1}
    assert attribute_sources("Workflow", texts, g) == {"plm": 1, "nx": 1, "cad": 1, "drw": 1}   # nobody mentions it


def test_chunk_sources_from_indexes_and_folders(client):
    client.post("/api/workspaces", json={"id": "src", "name": "Sources"})
    with session_scope() as s:
        d1 = Document(workspace_id="src", filename="tc-13: BOM topic", sha256="x1")
        d2 = Document(workspace_id="src", filename="cad/parts.txt", sha256="x2")
        d3 = Document(workspace_id="src", filename="", sha256="x3")
        s.add_all([d1, d2, d3])
        s.flush()
        c1 = Chunk(document_id=d1.id, workspace_id="src", seq=0, start=0, text="a")
        c2 = Chunk(document_id=d2.id, workspace_id="src", seq=0, start=0, text="b")
        c3 = Chunk(document_id=d3.id, workspace_id="src", seq=0, start=0, text="c")
        s.add_all([c1, c2, c3])
        s.flush()
        for src, ext in (("tc-13", "1"), ("tc-14", "2"), ("tc-13", "3")):
            s.add(ExternalChunk(workspace_id="src", source=src, external_id=ext, content_sha="h", chunk_id=c1.id))
        s.flush()
        out = chunk_sources(s, "src", [c1.id, c2.id, c3.id, c1.id])
    assert out == {c1.id: ["tc-13", "tc-14"], c2.id: ["cad"], c3.id: ["documents"]}


# ── applying a reviewed proposal ────────────────────────────────────────────
RESULT = {
    "proposal": {
        "classes": [{"name": "BomLine", "description": "line", "parent": None, "aliases": ["BOMItem", "BillOfMaterialsLine"]},
                    {"name": "Drawing", "parent": None}],
        "relations": [{"name": "hasBomLine", "domain": "Assembly", "range": "BomLine", "aliases": ["hasBOMLines"]}],
    },
    "families": [
        {"id": "class:BomLine", "kind": "class", "canonical": "BomLine", "matches_existing": None,
         "members": [{"name": "BomLine", "definition": {"name": "BomLine", "description": "line"}},
                     {"name": "BOMItem", "definition": {"name": "BOMItem", "description": "item", "parent": "Part"}},
                     {"name": "BillOfMaterialsLine", "definition": {"name": "BillOfMaterialsLine"}}]},
        {"id": "class:Part", "kind": "class", "canonical": "Part", "matches_existing": "Part",
         "members": [{"name": "Parts", "definition": {"name": "Parts", "description": "pieces"}},
                     {"name": "PartItem", "definition": {"name": "PartItem"}}]},
        {"id": "class:Gizmo", "kind": "class", "canonical": "Gizmo", "matches_existing": None, "kept": False,
         "members": [{"name": "Gizmo", "definition": {"name": "Gizmo", "description": "low support"}},
                     {"name": "Gizmos", "definition": {"name": "Gizmos"}}]},
        {"id": "relation:hasBomLine", "kind": "relation", "canonical": "hasBomLine", "matches_existing": None,
         "domain": "Assembly", "range": "BomLine",
         "members": [{"name": "hasBomLine", "definition": {"name": "hasBomLine", "domain": "Assembly", "range": "BomLine"}},
                     {"name": "hasBOMLines", "definition": {"name": "hasBOMLines", "domain": "Assembly", "range": "BomLine"}}]},
        {"id": "relation:hasComponent", "kind": "relation", "canonical": "hasComponent", "matches_existing": "hasComponent",
         "members": [{"name": "includesPart"}]},
    ],
}


def names(onto, kind="classes"):
    return {x.name: x for x in getattr(onto, kind)}


def test_apply_without_decisions_is_the_old_behaviour():
    o = apply_selection(EXISTING, RESULT, ["BomLine"], ["hasBomLine"])
    assert names(o)["BomLine"].aliases == ["BOMItem", "BillOfMaterialsLine"]
    assert "hasBomLine" in names(o, "relations") and "Drawing" not in names(o)
    assert names(o)["Part"].aliases == []
    # a propose_schema result (no families) works as before
    o = apply_selection(EXISTING, {"proposal": {"classes": [{"name": "Drawing"}], "relations": []}}, ["Drawing"], [])
    assert "Drawing" in names(o)


def test_apply_merge_adds_aliases_to_existing_terms():
    o = apply_selection(EXISTING, RESULT, [], [], [{"id": "class:Part"}, {"id": "relation:hasComponent", "action": "merge"},
                                                  {"id": "class:BomLine"}])
    assert names(o)["Part"].aliases == ["Parts", "PartItem"]
    assert names(o, "relations")["hasComponent"].aliases == ["containsPart", "includesPart"]
    assert "BomLine" in names(o)          # merging a family selects its canonical class
    # a family below min support can still be accepted by a reviewer (built from its definition)
    o = apply_selection(EXISTING, RESULT, [], [], [{"id": "class:Gizmo"}])
    assert names(o)["Gizmo"].description == "low support" and names(o)["Gizmo"].aliases == ["Gizmos"]


def test_apply_rename_rewrites_references():
    o = apply_selection(EXISTING, RESULT, ["BomLine"], ["hasBomLine"],
                        [{"id": "class:BomLine", "action": "rename", "name": "BillOfMaterialsLine"},
                         {"id": "relation:hasBomLine", "action": "rename", "name": "hasLine"}])
    c = names(o)["BillOfMaterialsLine"]
    assert "BomLine" not in names(o) and c.aliases == ["BomLine", "BOMItem"]
    r = names(o, "relations")["hasLine"]
    assert r.range == "BillOfMaterialsLine" and r.aliases == ["hasBomLine", "hasBOMLines"]


def test_apply_split_keeps_members_apart():
    o = apply_selection(EXISTING, RESULT, ["BomLine"], ["hasBomLine"],
                        [{"id": "class:BomLine", "action": "split", "members": ["BOMItem"]},
                         {"id": "relation:hasBomLine", "action": "split"}])
    cls = names(o)
    assert cls["BomLine"].aliases == ["BillOfMaterialsLine"] and cls["BOMItem"].parent == "Part"
    assert cls["BOMItem"].description == "item" and cls["BOMItem"].aliases == []
    rels = names(o, "relations")
    assert rels["hasBOMLines"].range == "BomLine" and rels["hasBomLine"].aliases == []
    # split of a family that matches an existing class: the variants become classes of their own
    o = apply_selection(EXISTING, RESULT, [], [], [{"id": "class:Part", "action": "split", "members": ["Parts"]}])
    assert names(o)["Parts"].description == "pieces" and names(o)["Part"].aliases == []


@pytest.mark.parametrize("decision,msg", [
    ({"id": "class:Nope"}, "unknown family"),
    ({"id": "class:BomLine", "action": "rename"}, "needs a name"),
    ({"id": "class:Part", "action": "rename", "name": "Component"}, "matches the existing"),
    ({"id": "class:BomLine", "action": "split", "members": ["Drawing"]}, "variants of the family"),
])
def test_apply_rejects_bad_decisions(decision, msg):
    with pytest.raises(ValueError, match=msg):
        apply_selection(EXISTING, RESULT, [], [], [decision])


# ── ontology model: aliases are kept, prompted, exported and imported ───────
def test_aliases_in_prompt_export_and_import(tmp_path):
    assert "(also called: ECN)" in EXISTING.compact_prompt()
    assert "(also called: containsPart)" in EXISTING.compact_prompt()
    ttl = owl_turtle(EXISTING)
    assert "altLabel" in ttl and '"ECN"' in ttl
    f = tmp_path / "onto.ttl"
    f.write_text(ttl)
    rep = import_files([("onto.ttl", f.read_bytes())])
    onto = rep[0] if isinstance(rep, tuple) else rep.ontology
    assert names(onto)["ChangeNotice"].aliases == ["ECN"]
    assert names(onto, "relations")["hasComponent"].aliases == ["containsPart"]
    old = Ontology.model_validate({"classes": [{"name": "Part"}]})     # stored versions without aliases still load
    assert old.classes[0].aliases == []


# ── end to end: induce over two sources with the fake LLM ───────────────────
DOCS = {
    "plm/bom.txt": "Each BOM line points to a part. An ECO (engineering change order) affects parts and BOM lines.",
    "plm/eco.txt": "Engineering change orders affect parts. The bill of materials line lists quantities.",
    "cad/bom.txt": "In CAD the bill-of-materials line is generated from the assembly. ECOs affect parts.",
    "cad/parts.txt": "Parts are placed in an assembly. BOM lines and engineering change orders are exported.",
}


def variant_rounds():
    rounds = iter([
        {"classes": [{"name": "BOMLine", "description": "A line of a bill of materials"}, {"name": "ECO"},
                     {"name": "Parts", "description": "Physical parts"}],
         "relations": [{"name": "hasBomLine", "domain": "Assembly", "range": "BOMLine", "view": "entity"}]},
        {"classes": [{"name": "BillOfMaterialsLine"}, {"name": "EngineeringChangeOrder", "description": "A change"}],
         "relations": [{"name": "hasBOMLines", "domain": "Assembly", "range": "BillOfMaterialsLine", "view": "entity"},
                       {"name": "affects", "domain": "EngineeringChangeOrder", "range": "Part", "view": "entity"}]},
        {"classes": [{"name": "BomLines"}, {"name": "Eco"}, {"name": "Parts"}],
         "relations": [{"name": "affects", "domain": "Eco", "range": "Part", "view": "entity"}]},
        {"classes": [{"name": "BOMLine"}, {"name": "EngineeringChangeOrder"}],
         "relations": []},
    ] * 20)
    return lambda system, user: next(rounds)


@pytest.fixture
def plm(client, tmp_path, monkeypatch):
    for rel, text in DOCS.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    llm = FakeLLM({"SchemaProposal": variant_rounds(), "text": lambda s, u: "ok"})
    set_llm(llm)
    client.post("/api/workspaces", json={"id": "plm", "name": "PLM"})
    onto = {"classes": [{"name": "Part", "description": "A manufactured item"}, {"name": "Assembly", "parent": "Part"}],
            "relations": []}
    assert client.put("/api/workspaces/plm/ontology", json={"ontology": onto, "note": "base"}).status_code == 200
    client.post("/api/workspaces/plm/documents/inbox", json={"path": "", "extract": False})
    jobs.drain()
    yield llm
    set_llm(None)


def induce(client, **params):
    body = {"rounds": 4, "chunks_per_round": 1, "min_support": 2, "seed": 3, **params}
    r = client.post("/api/workspaces/plm/ontology/induce", json=body)
    assert r.status_code == 202, r.text
    jobs.drain()
    job = client.get(f"/api/workspaces/plm/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "done", job
    return job["result"], r.json()["job_id"]


def test_induce_reconciles_variants_across_sources(client, plm):
    res, _ = induce(client, glossary=GLOSSARY)
    prop = res["proposal"]
    assert {c["name"] for c in prop["classes"]} == {"BOMLine", "EngineeringChangeOrder"}
    bom = next(c for c in prop["classes"] if c["name"] == "BOMLine")
    assert set(bom["aliases"]) == {"BillOfMaterialsLine", "BomLines"}
    rel = {r["name"]: r for r in prop["relations"]}
    assert rel["hasBomLine"]["range"] == "BOMLine" and rel["hasBomLine"]["aliases"] == ["hasBOMLines"]
    assert rel["affects"]["domain"] == "EngineeringChangeOrder"
    fams = {f["id"]: f for f in res["families"]}
    assert fams["class:BOMLine"]["support"] == 4 and fams["class:BOMLine"]["source_count"] == 2
    assert set(fams["class:BOMLine"]["sources"]) == {"plm", "cad"}
    reasons = {m["name"]: m["reason"] for m in fams["class:EngineeringChangeOrder"]["members"]}
    assert reasons == {"EngineeringChangeOrder": "canonical", "ECO": "glossary", "Eco": "glossary"}
    assert fams["class:Part"]["matches_existing"] == "Part" and fams["class:Part"]["kept"]
    assert all("definition" in m for f in res["families"] for m in f["members"])
    rec = res["reconciliation"]
    assert rec["enabled"] and rec["method"] == "string" and rec["glossary_terms"] == 2
    assert rec["matched_existing"] == 1 and rec["families"] == 4 and rec["merged_variants"] == 6
    assert set(res["source_support"]["BOMLine"]) == {"plm", "cad"}
    assert res["merged"]["ECO"] == "EngineeringChangeOrder" and res["merged"]["Parts"] == "Part"
    assert "variants reconciled into 4 term families" in prop["rationale"]
    assert res["support"]["BOMLine"] == 4 and "Part" not in res["support"]


def test_reviewer_decisions_through_the_api(client, plm):
    res, jid = induce(client, glossary=GLOSSARY)
    r = client.post("/api/workspaces/plm/ontology/apply-proposal", json={
        "job_id": jid, "classes": ["BOMLine", "EngineeringChangeOrder"], "relations": ["hasBomLine", "affects"],
        "families": [{"id": "class:Part"},
                     {"id": "class:BOMLine", "action": "rename", "name": "BillOfMaterialsLine"},
                     {"id": "class:EngineeringChangeOrder", "action": "split", "members": ["ECO"]}]})
    assert r.status_code == 200, r.text
    onto = client.get("/api/workspaces/plm/ontology").json()["ontology"]
    cls = {c["name"]: c for c in onto["classes"]}
    assert cls["Part"]["aliases"] == ["Parts"]
    assert set(cls["BillOfMaterialsLine"]["aliases"]) == {"BOMLine", "BomLines"} and "BOMLine" not in cls
    assert "ECO" in cls and cls["EngineeringChangeOrder"]["aliases"] == ["Eco"]
    rels = {x["name"]: x for x in onto["relations"]}
    assert rels["hasBomLine"]["range"] == "BillOfMaterialsLine"
    bad = client.post("/api/workspaces/plm/ontology/apply-proposal",
                      json={"job_id": jid, "families": [{"id": "class:Part", "action": "rename", "name": "Piece"}]})
    assert bad.status_code == 422 and "existing" in bad.text
    bad = client.post("/api/workspaces/plm/ontology/apply-proposal",
                      json={"job_id": jid, "families": [{"id": "class:Part", "action": "drop"}]})
    assert bad.status_code == 422


def test_old_clients_and_reconcile_off(client, plm):
    res, jid = induce(client, reconcile=False)
    assert res["reconciliation"] == {"enabled": False} and res["families"] == [] and res["source_support"] == {}
    names_ = {c["name"] for c in res["proposal"]["classes"]}
    assert "Parts" in names_ and all(not c["aliases"] for c in res["proposal"]["classes"])
    r = client.post("/api/workspaces/plm/ontology/apply-proposal",
                    json={"job_id": jid, "classes": sorted(names_), "relations": []})
    assert r.status_code == 200, r.text
    # reconcile on, client sends only names: classes applied with their aliases, nothing else changes
    res, jid = induce(client)
    r = client.post("/api/workspaces/plm/ontology/apply-proposal",
                    json={"job_id": jid, "classes": [c["name"] for c in res["proposal"]["classes"]], "relations": []})
    assert r.status_code == 200, r.text


def test_auto_apply_adds_aliases_and_glossary_file(client, plm, tmp_path, monkeypatch):
    gfile = tmp_path / "glossary.yaml"
    gfile.write_text("'*':\n  BOM: Bill of materials\nplm:\n  ECO: Engineering change order\n")
    monkeypatch.setattr(get_settings(), "induce_glossary_file", str(gfile))
    res, _ = induce(client, auto_apply=True)
    assert res["reconciliation"]["glossary_terms"] == 2 and res["applied_version"]
    onto = client.get("/api/workspaces/plm/ontology").json()["ontology"]
    cls = {c["name"]: c for c in onto["classes"]}
    assert cls["Part"]["aliases"] == ["Parts"] and "EngineeringChangeOrder" in cls
    # a broken glossary file is logged and ignored
    monkeypatch.setattr(get_settings(), "induce_glossary_file", str(tmp_path / "missing.yaml"))
    res, _ = induce(client, similarity_threshold=0.95)
    assert res["reconciliation"]["glossary_terms"] == 0 and res["reconciliation"]["similarity_threshold"] == 0.95


def test_api_validates_reconcile_params(client, plm):
    url = "/api/workspaces/plm/ontology/induce"
    assert client.post(url, json={"similarity_threshold": 0.2}).status_code == 422
    assert client.post(url, json={"adjudicate": 99}).status_code == 422
    assert client.post(url, json={"glossary": {str(i): "x" for i in range(2001)}}).status_code == 422
    r = client.post("/api/workspaces/plm/autobuild", json={"rounds": 4, "min_support": 2, "glossary": GLOSSARY,
                                                            "auto_apply_ontology": False})
    assert r.status_code == 202
    jobs.drain()
    res = client.get(f"/api/workspaces/plm/jobs/{r.json()['job_id']}").json()["result"]
    assert res["induce"]["reconciliation"]["glossary_terms"] == 2


def test_cli_flags(client, plm, tmp_path, capsys):
    g = tmp_path / "g.json"
    g.write_text(json.dumps(GLOSSARY))
    cli.main(["induce", "--ws", "plm", "--rounds", "4", "--chunks-per-round", "1", "--min-support", "2",
              "--glossary", str(g), "--similarity-threshold", "0.92"])
    out = capsys.readouterr().out
    assert "reconciliation (string, threshold 0.92)" in out and "= existing Part <- Parts" in out
    assert "seen in 2 sources" in out
    cli.main(["induce", "--ws", "plm", "--rounds", "4", "--chunks-per-round", "1", "--no-reconcile"])
    assert "reconciliation" not in capsys.readouterr().out
    bad = tmp_path / "bad.yaml"
    bad.write_text("- a\n")
    with pytest.raises(SystemExit, match="glossary"):
        cli.main(["induce", "--ws", "plm", "--glossary", str(bad)])


def test_canonical_prefers_the_singular_spelling():
    cmap, _, _ = reconcile_classes(observed(obs("Analyses"), obs("Analysis", rounds=(1,))), Ontology(), ReconcileOptions())
    assert cmap["Analyses"] == "Analysis"
