"""approve_batch: same outcome as one-by-one approval (validation, cascade, provenance, audit, entity index) with
one parallel graph write per batch; failures stay pending with the error; the metadata import uses it."""

from graphbuilder.db import AuditEvent, Candidate, EntityIndex, Workspace, session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.graph.base import edge_id, node_id
from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.pipeline.review import approve_batch

ONTO = Ontology(classes=[ClassDef(name="Task"), ClassDef(name="Command")],
                relations=[RelationDef(name="usesCommand", domain="Task", range="Command")])


def ent(ws, cls, name, status="pending"):
    return Candidate(workspace_id=ws, kind="entity", status=status, entity_id=node_id(ws, cls, name.lower()),
                     payload={"class_name": cls, "name": name, "properties": {}, "aliases": []},
                     confidence=1.0, evidence=f"{cls}: {name}", evidence_verified=True, errors=[])


def rel(ws, a: Candidate, b: Candidate, relation="usesCommand"):
    def end(c):
        return {"entity_id": c.entity_id, "class_name": c.payload["class_name"], "name": c.payload["name"]}
    return Candidate(workspace_id=ws, kind="relation", entity_id=edge_id(ws, a.entity_id, relation, b.entity_id),
                     payload={"source": end(a), "relation": relation, "target": end(b), "view": "entity"},
                     confidence=1.0, evidence="e", evidence_verified=True, errors=[])


def test_approve_batch_outcomes(client):
    ws = "rb"
    store = get_graph_store()
    with session_scope() as s:
        s.add(Workspace(id=ws, name=ws, created_by="t"))
        hole_task, hole, bad = ent(ws, "Task", "Create a hole"), ent(ws, "Command", "Hole"), ent(ws, "Widget", "X")
        extrude = ent(ws, "Command", "Extrude")
        s.add(extrude)                                         # pending, NOT in the batch: needs the cascade
        r_ok, r_cascade, r_bad = rel(ws, hole_task, hole), rel(ws, hole_task, extrude), rel(ws, hole_task, bad)
        r_wrong = rel(ws, hole, hole_task)                     # Command -> Task violates the domain/range
        r_missing = rel(ws, hole_task, ent(ws, "Command", "Ghost"))   # valid, but endpoint nowhere
        batch = [hole_task, hole, bad, r_ok, r_cascade, r_bad, r_wrong, r_missing]
        s.add_all(batch)
        s.flush()
        failed = approve_batch(s, store, ONTO, ws, batch, "process:metadata")
        assert set(failed) == {bad.id, r_bad.id, r_wrong.id, r_missing.id}
        assert "Widget" in failed[r_bad.id] and failed[r_missing.id] == "relation endpoints are not in the graph"
        assert hole_task.status == hole.status == r_ok.status == r_cascade.status == extrude.status == "approved"
        assert bad.status == r_bad.status == r_wrong.status == r_missing.status == "pending"
        assert bad.errors and r_wrong.errors and r_missing.errors
        assert hole.reviewer == "process:metadata" and hole.reviewed_at is not None
        n_audit = s.query(AuditEvent).filter(AuditEvent.workspace_id == ws,
                                             AuditEvent.action == "candidate.auto_approve").count()
        assert n_audit == 5
        assert s.get(EntityIndex, hole.entity_id) is not None   # entity search sees approved entities
    nodes = {n.id: n for n in store.get_nodes(ws, [hole_task.entity_id, hole.entity_id, extrude.entity_id])}
    assert len(nodes) == 3 and nodes[hole.entity_id].sources[0].candidate_id == hole.id   # provenance
    sub = store.neighborhood(ws, [hole_task.entity_id])
    assert {e.id for e in sub.edges} == {r_ok.entity_id, r_cascade.entity_id}


def test_metadata_import_writes_one_graph_batch_per_import_batch(client, tmp_path, monkeypatch):
    import json

    from graphbuilder.rag.importer import sync_source
    from graphbuilder.rag.sources import SourcesFile

    calls = []
    store = get_graph_store()
    orig = store.upsert_many

    def spy(ws, nodes, edges):
        calls.append((len(nodes), len(edges)))
        return orig(ws, nodes, edges)

    monkeypatch.setattr(store, "upsert_many", spy)
    docs = [{"chunk_id": f"c{i}", "content": f"Step {i} of the hole task.", "parents": "t-hole", "title": "Hole",
             "topic_type": "task", "application": ["Part"], "command_context": "Hole", "product": "Acme MCAD",
             "version": "2027"} for i in range(5)]
    f = tmp_path / "mcad.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in docs))
    cfg = SourcesFile(fields={"id": "chunk_id", "text": "content", "parent": "parents", "title": "title",
                              "product": "product", "version": "version"},
                      metadata={"entities": [{"field": "application", "class": "Application"},
                                             {"field": "command_context", "class": "Command"}],
                                "topic": {"id": "parents", "name": "title", "type": "topic_type"},
                                "relations": [{"from": "command_context", "relation": "availableIn",
                                               "to": "application"},
                                              {"from": "topic", "relation": "usesCommand", "to": "command_context"}]},
                      indexes=[{"jsonl": str(f), "name": "mcad", "product": "Acme MCAD", "version": "2027",
                                "workspace": "mb"}])
    client.post("/api/workspaces", json={"id": "mb", "name": "mb"})
    st = sync_source("mb", cfg, cfg.indexes[0], "t")
    assert st["metadata_entities"] == 3 and st["metadata_relations"] == 2 and st["metadata_errors"] == 0
    assert calls == [(3, 2)]                                   # one parallel write for the whole batch
