"""GraphBuilder command line — bulk operations for large document collections.

  python -m graphbuilder.cli autobuild ./pdfs --ws loans --seed bfsi --auto-approve 0.9
  python -m graphbuilder.cli ingest ./pdfs --ws loans [--extract]
  python -m graphbuilder.cli induce --ws loans --rounds 12 --min-support 3 --apply
  python -m graphbuilder.cli extract --ws loans --auto-approve 0.9
  python -m graphbuilder.cli library list                # open ontologies: FIBO, IOF, SOSA/SSN, GS1, schema.org
  python -m graphbuilder.cli library import fibo-loans --ws loans
  python -m graphbuilder.cli work                       # run a worker in the foreground
  python -m graphbuilder.cli status --ws loans [--watch]
  python -m graphbuilder.cli export --ws loans --format ttl -o graph.ttl
  python -m graphbuilder.cli rag preflight --all              # check every index against rag-sources.yaml (reads only)
  python -m graphbuilder.cli rag profile --all --csv p.csv    # chunk counts, field fill, estimated graph size (reads only)
  python -m graphbuilder.cli rag gen-questions src --n 200 --out eval.jsonl   # labelled test questions from the index
  python -m graphbuilder.cli rag gate --candidate new.yaml --file eval.jsonl  # regression check before a change
  python -m graphbuilder.cli export --ws tc --format okf --product PDM --version 2412 -o tc-okf/   # or .zip
  python -m graphbuilder.cli rag list                                        # indexes in config/rag-sources.yaml
  python -m graphbuilder.cli rag sync --all [--extract]                      # stream every index -> its workspace
  python -m graphbuilder.cli rag estimate --ws tc-2412 [--workers 8]         # chunks, dedup, tokens, hours
  python -m graphbuilder.cli rag extract --ws pdm --latest [--max-chunks 2000]
  python -m graphbuilder.cli rag context --ws pdm -q "How do I load Viewer3D graphics in PDM?"
  python -m graphbuilder.cli rag cosmos-check --ws pdm                # live write/read/traverse test
  python -m graphbuilder.cli rag eval --ws pdm --file eval.jsonl --k 8  # index vs graph vs fused, best weight
  python -m graphbuilder.cli structured introspect --ws loans --name core --source core [--llm]
  python -m graphbuilder.cli structured introspect --ws loans --name core --om-schema mysql_prod.bank.core --source core
  python -m graphbuilder.cli structured export <id> --ws loans -o out/       # mapping.ttl (R2RML) + ontology.ttl
  python -m graphbuilder.cli structured apply <id> --ws loans                 # add new classes to the ontology
  python -m graphbuilder.cli structured load <id> --ws loans [--nt data.nt]   # rows -> graph (or N-Triples file)

In Docker:  docker compose exec api python -m graphbuilder.cli autobuild /data/inbox/loans --ws loans --seed bfsi
The command only queues work; workers (`docker compose up --scale worker=3`) do the extraction.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from sqlalchemy import func, select

from . import jobs
from .db import Candidate, Document, Job, LlmCall, Workspace, audit, get_engine, session_scope
from .ontology import service as onto_svc
from .ontology.seeds import load_seed

ACTOR = "cli"


def _ensure_ws(ws: str, seed: str | None, create: bool) -> None:
    with session_scope() as s:
        if s.get(Workspace, ws):
            return
        if not create:
            sys.exit(f"workspace '{ws}' does not exist (add --seed NAME or --create)")
        s.add(Workspace(id=ws, name=ws, created_by=ACTOR))
        s.flush()
        audit(s, ws, ACTOR, "workspace.create", "workspace", ws)
        if seed:
            onto_svc.save_version(s, ws, load_seed(seed), ACTOR, f"seed:{seed}")
        print(f"created workspace {ws}" + (f" with seed {seed}" if seed else ""))


def _job(ws: str, kind: str, params: dict) -> str:
    """Create a job already marked running by this CLI process, so no background worker can claim it."""
    with session_scope() as s:
        j = Job(workspace_id=ws, kind=kind, params=params, created_by=ACTOR, status="running",
                worker="cli", attempts=jobs.MAX_ATTEMPTS)
        s.add(j)
        s.flush()
        return j.id


def _run_now(job_id: str) -> dict:
    """Run a job synchronously in this process (used for induce so the CLI can report results)."""
    jobs.run_job(job_id)
    with session_scope() as s:
        j = s.get(Job, job_id)
        if j.status != "done":
            sys.exit(f"job failed: {j.error.splitlines()[0] if j.error else j.status}")
        return j.result


def cmd_ingest(a) -> None:
    _ensure_ws(a.ws, a.seed, a.create or bool(a.seed))
    folder = Path(a.folder).resolve()
    if not folder.is_dir():
        sys.exit(f"not a folder: {folder}")
    t0 = time.time()
    r = jobs.ingest_folder(a.ws, folder, ACTOR, recursive=not a.no_recursive, extract=a.extract,
                           auto_approve_threshold=a.auto_approve)
    print(json.dumps({**r, "seconds": round(time.time() - t0, 1)}, indent=2))


def _reconcile_params(a) -> dict:
    """--no-reconcile / --glossary FILE / --similarity-threshold as induce job params."""
    out: dict = {"reconcile": not getattr(a, "no_reconcile", False)}
    if getattr(a, "glossary", None):
        from .pipeline.reconcile import load_glossary

        try:
            out["glossary"] = load_glossary(a.glossary, a.ws)
        except (OSError, ValueError) as e:
            sys.exit(f"glossary: {e}")
    if getattr(a, "similarity_threshold", None) is not None:
        out["similarity_threshold"] = a.similarity_threshold
    return out


def _print_families(r: dict, limit: int = 15) -> None:
    rec = r.get("reconciliation") or {}
    if not rec.get("enabled"):
        return
    print(f"reconciliation ({rec['method']}, threshold {rec['similarity_threshold']}): "
          f"{rec['families']} families, {rec['merged_variants']} variants merged, "
          f"{rec['matched_existing']} matched existing terms, {rec['sources']} sources")
    for f in r.get("families", [])[:limit]:
        target = f"= existing {f['matches_existing']}" if f.get("matches_existing") else f"{f['canonical']}"
        variants = ", ".join(f"{m['name']} ({m['reason']}{'' if m['score'] == 1 else ' ' + str(m['score'])})"
                             for m in f["members"] if m["name"] != f["canonical"])
        print(f"  {f['kind']} {target} <- {variants}  · seen in {f['source_count']} sources"
              + ("" if f.get("kept") else "  [below min support]"))


def cmd_induce(a) -> None:
    questions = []
    if getattr(a, "questions", None):
        questions = [ln.strip() for ln in Path(a.questions).read_text(encoding="utf-8").splitlines()
                     if ln.strip() and not ln.lstrip().startswith("#")]
    jid = _job(a.ws, "induce_ontology", {"rounds": a.rounds, "chunks_per_round": a.chunks_per_round,
                                         "min_support": a.min_support, "auto_apply": a.apply, "seed": a.seed_rng,
                                         "questions": questions, **_reconcile_params(a)})
    r = _run_now(jid)
    p = r["proposal"]
    print(f"rounds={r['rounds']} sampled_documents={r['sampled_documents']}"
          + (f" questions={r.get('questions_used')} question_chunks={r.get('question_chunks')}"
             if r.get("questions_used") else ""))
    print(f"classes  (+{len(p['classes'])}): " + ", ".join(
        f"{c['name']}[{r['support'].get(c['name'], '?')}]" for c in p["classes"]))
    print(f"relations(+{len(p['relations'])}): " + ", ".join(
        f"{x['domain']}-{x['name']}->{x['range']}" for x in p["relations"]))
    _print_families(r)
    if r.get("rejected_low_support"):
        print(f"rejected (low support): {', '.join(r['rejected_low_support'][:30])}")
    print(f"applied as ontology v{r['applied_version']}" if r.get("applied_version")
          else "not applied — review in the UI (Ontology) or rerun with --apply")


def cmd_extract(a) -> None:
    n = jobs.enqueue_pending_extractions(a.ws, ACTOR, a.auto_approve)
    print(f"queued {n} documents for extraction (auto-approve >= {a.auto_approve})" if a.auto_approve is not None
          else f"queued {n} documents for extraction (all facts go to Review)")


def cmd_autobuild(a) -> None:
    _ensure_ws(a.ws, a.seed, True)
    for pack in a.library:
        print(f"importing ontology pack {pack} …")
        cmd_library(argparse.Namespace(action="import", pack=pack, ws=a.ws, replace=False, dry_run=False))
    print("1/3 ingesting …")
    cmd_ingest(argparse.Namespace(ws=a.ws, seed=None, create=False, folder=a.folder, no_recursive=a.no_recursive,
                                  extract=False, auto_approve=None))
    if not a.no_induce:
        print("2/3 learning the ontology from the corpus …")
        cmd_induce(argparse.Namespace(ws=a.ws, rounds=a.rounds, chunks_per_round=a.chunks_per_round,
                                      min_support=a.min_support, apply=True, seed_rng=None,
                                      questions=getattr(a, "questions", None),
                                      no_reconcile=getattr(a, "no_reconcile", False),
                                      glossary=getattr(a, "glossary", None),
                                      similarity_threshold=getattr(a, "similarity_threshold", None)))
    print("3/3 queueing extraction …")
    cmd_extract(argparse.Namespace(ws=a.ws, auto_approve=a.auto_approve))
    print("Workers are extracting now. Follow progress with:  python -m graphbuilder.cli status --ws "
          f"{a.ws} --watch   (or the Ingest page)")


def _status(ws: str) -> dict:
    with session_scope() as s:
        docs = dict(s.execute(select(Document.status, func.count()).where(Document.workspace_id == ws)
                              .group_by(Document.status)).all())
        cands = dict(s.execute(select(Candidate.status, func.count()).where(Candidate.workspace_id == ws)
                               .group_by(Candidate.status)).all())
        auto = s.scalar(select(func.count()).select_from(Candidate).where(
            Candidate.workspace_id == ws, Candidate.reviewer == "system:auto"))
        pending = s.scalar(select(func.coalesce(func.sum(Document.n_chunks), 0)).where(
            Document.workspace_id == ws, Document.status.in_(["queued", "processing"]))) or 0
        lat = s.scalars(select(LlmCall.latency_ms).where(LlmCall.workspace_id == ws, LlmCall.purpose == "extract")
                        .order_by(LlmCall.created_at.desc()).limit(50)).all()
        workers = s.scalar(select(func.count(func.distinct(Job.worker))).where(Job.status == "running")) or 1
    avg = sum(lat) / len(lat) / 1000 if lat else None
    return {"documents": docs, "candidates": cands, "auto_approved": auto, "pending_chunks": pending,
            "avg_chunk_s": round(avg, 1) if avg else None, "workers": workers,
            "eta_min": round(pending * avg / workers / 60, 1) if avg else None}


def cmd_status(a) -> None:
    while True:
        st = _status(a.ws)
        print(time.strftime("%H:%M:%S"), json.dumps(st))
        if not a.watch or not st["pending_chunks"]:
            break
        time.sleep(a.interval)


def _sync_line(live: dict) -> None:
    """One updating terminal line per index: read / total, rate, ETA, new / dedup."""
    tot = live.get("total")
    pct = f" ({live['seen'] / tot:.0%})" if tot else ""
    eta = f" · ~{live['eta_s'] // 60:.0f} min left" if live.get("eta_s") else ""
    print(f"  {live.get('source', '')}: {live['seen']:,}{f' of {tot:,}' if tot else ''}{pct} · "
          f"{live.get('rate_per_s', 0):,.0f}/s{eta} · {live.get('new_chunks', 0):,} new · "
          f"{live.get('deduplicated', 0):,} dedup      ", end="\r", flush=True)


def cmd_export(a) -> None:
    from .graph import get_graph_store
    from .ontology.export import instances_to_rdf

    if a.format == "okf":
        from .ontology.okf import build_bundle, to_zip, validate, write_dir

        with session_scope() as s:
            v, onto = onto_svc.get_active(s, a.ws)
            files = build_bundle(s, get_graph_store(), onto, a.ws, product=a.product, version=a.version,
                                 limit=a.limit, ontology_version=v)
        out = a.output or f"{a.ws}-okf"
        if out.endswith(".zip"):
            Path(out).write_bytes(to_zip(files, Path(out).stem))
        else:
            write_dir(files, out)
        bad = validate(files)
        print(f"wrote OKF bundle ({len(files)} files) to {out}" + (f"; {len(bad)} problems" if bad else "; conformant"))
        for b in bad[:20]:
            print("  " + b)
        return
    sub = get_graph_store().export(a.ws, a.limit)
    if a.format == "json":
        data = sub.model_dump_json(indent=2)
    else:
        with session_scope() as s:
            _, onto = onto_svc.get_active(s, a.ws)
        data = instances_to_rdf(onto, [n.model_dump() for n in sub.nodes],
                                [e.model_dump() for e in sub.edges]).serialize(format="turtle")
    Path(a.output).write_text(data, encoding="utf-8") if a.output else sys.stdout.write(data)
    if a.output:
        print(f"wrote {len(sub.nodes)} nodes, {len(sub.edges)} edges to {a.output}")


def cmd_library(a) -> None:
    from .ontology.library import import_pack, list_packs

    if a.action == "list":
        for p in list_packs():
            print(f"{p['id']:24s} {p['domain']:22s} {p['license']:12s} {p['name']}")
        return
    if not a.pack or not a.ws:
        sys.exit("usage: library import <pack-id> --ws WORKSPACE [--replace] [--dry-run]")
    onto, rep, fr = import_pack(a.pack)
    print(f"{a.pack}: {len(fr.files)} files, {rep.classes} classes, {rep.relations} relations, "
          f"{rep.datatype_properties} properties, {len(fr.unresolved)} unresolved imports")
    if a.dry_run:
        return
    _ensure_ws(a.ws, None, True)
    with session_scope() as s:
        _, cur = onto_svc.get_active(s, a.ws)
        result = onto if (a.replace or not cur.classes) else cur.merge(onto)
        v = onto_svc.save_version(s, a.ws, result, ACTOR, f"library {'replace' if a.replace else 'merge'}: {a.pack}")
    print(f"saved ontology v{v} for workspace {a.ws} ({len(result.classes)} classes)")


def cmd_rebuild(a) -> None:
    from .graph import get_graph_store
    from .pipeline.review import rebuild_graph

    with session_scope() as s:
        _, onto = onto_svc.get_active(s, a.ws)
        res = rebuild_graph(s, get_graph_store(), onto, a.ws, clear=a.clear)
        audit(s, a.ws, ACTOR, "graph.rebuild", "workspace", a.ws, **res)
    print(f"rebuilt graph for {a.ws}: {res['nodes']} nodes, {res['edges']} edges ({res['skipped']} skipped)")


def cmd_structured(a) -> None:  # noqa: C901 - small dispatcher
    from rdflib import Graph

    from .db import MappingProject
    from .llm import get_llm
    from .ontology.export import owl_turtle
    from .structured.mapping import Mapping, apply_to_ontology, suggest_with_llm
    from .structured.r2rml import to_r2rml
    from .structured.service import StructuredError, introspect, resolve_connection, summary
    from .structured.sources import SchemaSnapshot

    def project(s):
        p = s.get(MappingProject, a.id or "")
        if p is None or p.workspace_id != a.ws:
            sys.exit(f"mapping project '{a.id}' not found in {a.ws} (see: structured list --ws {a.ws})")
        return p

    try:
        if a.action == "list":
            with session_scope() as s:
                for p in s.scalars(select(MappingProject).where(MappingProject.workspace_id == a.ws)):
                    x = summary(p)
                    print(f"{x['id']}  {x['name']:20s} {x['origin']:12s} {x['included']}/{x['tables']} tables  "
                          f"{x['location']}")
            return
        if a.action == "introspect":
            _ensure_ws(a.ws, None, True)
            with session_scope() as s:
                _, onto = onto_svc.get_active(s, a.ws)
                p = introspect(s, a.ws, onto, name=a.name or "mapping", actor=ACTOR,
                               origin="openmetadata" if (a.om_schema or a.om_database) else "database",
                               connection=a.source or "", url=a.url or "", sql_schema=a.schema,
                               tables=a.tables.split(",") if a.tables else None,
                               om_database_schema=a.om_schema or "", om_database=a.om_database or "",
                               base_iri=a.base_iri)
                if a.llm:
                    p.mapping = suggest_with_llm(Mapping(**p.mapping), SchemaSnapshot(**p.snapshot), onto,
                                                 get_llm(), a.ws).model_dump()
                audit(s, a.ws, ACTOR, "structured.introspect", "mapping", p.id, location=p.location)
                print(f"mapping project {p.id}  ({p.location})")
                for t in p.mapping["tables"]:
                    cols = sum(1 for c in t["columns"] if c["include"])
                    print(f"  {t['table']:30s} -> {t['class_name']:24s} [{t['matched_by']}] {cols} props, "
                          f"{len(t['relations'])} relations")
                if not p.connection:
                    print("  note: no stored connection; set --source NAME (GB_SOURCES) to load rows")
            return
        with session_scope() as s:
            p = project(s)
            _, onto = onto_svc.get_active(s, a.ws)
            m = Mapping(**p.mapping)
            merged, added = apply_to_ontology(m, onto)
            if a.action == "export":
                out = Path(a.output or ".")
                out.mkdir(parents=True, exist_ok=True)
                (out / "mapping.ttl").write_text(to_r2rml(m, merged).serialize(format="turtle"))
                (out / "ontology.ttl").write_text(owl_turtle(merged))
                (out / "mapping.json").write_text(json.dumps(p.mapping, indent=2))
                print(f"wrote {out}/mapping.ttl (R2RML), ontology.ttl (OWL), mapping.json")
            elif a.action == "apply":
                if any(added.values()):
                    v = onto_svc.save_version(s, a.ws, merged, ACTOR, f"structured mapping: {p.name}")
                    print(f"ontology v{v}: +{added['classes']} classes, +{added['properties']} properties, "
                          f"+{added['relations']} relations")
                else:
                    print("ontology already covers this mapping")
            elif a.action == "load":
                if a.nt:
                    from .structured.r2rml import materialize

                    g = Graph()
                    res = materialize(m, merged, resolve_connection(p.connection), None, a.ws,
                                      limit_per_table=a.limit, ntriples=g)
                    g.serialize(a.nt, format="nt", encoding="utf-8")
                    print(f"wrote {len(g)} triples to {a.nt} (upload to S3 for the Neptune bulk loader)")
                    for e in res["errors"]:
                        print("  error:", e)
                    return
                pid = p.id
        if a.action == "load":
            res = _run_now(_job(a.ws, "materialize_mapping", {"project_id": pid, "limit_per_table": a.limit}))
            print(f"loaded {res['nodes']} nodes, {res['edges']} edges  {res['tables']}")
            for e in res["errors"]:
                print("  error:", e)
    except StructuredError as e:
        sys.exit(str(e))


def cmd_rag(a) -> None:  # noqa: C901 - small dispatcher
    from .rag.importer import estimate, queue_extraction, scoped_chunks
    from .rag.service import sources, sync_all, sync_one

    if a.action == "list":
        for x in sources().indexes:
            kind = "azure" if x.index else "opensearch" if x.opensearch_index else "jsonl"
            print(f"{x.name:28s} {kind:10s} ws={x.ws:24s} {x.product} {x.version}{'' if x.enabled else '  (disabled)'}")
        return
    if a.action == "preflight":
        from .rag.preflight import format_result, preflight

        cfg = sources()
        targets = [cfg.get(a.source)] if a.source else [x for x in cfg.indexes if x.enabled]
        results = []
        for src in targets:
            with session_scope() as s:
                from .db import Workspace

                onto = onto_svc.get_active(s, src.ws)[1] if s.get(Workspace, src.ws) else None
            r = preflight(cfg, src, sample=a.sample or 5, ontology=onto)
            results.append(r)
            if not a.json:
                print(format_result(r) + "\n", flush=True)
        if a.json:
            print(json.dumps([r.model_dump() for r in results], indent=1))
        bad = sum(r.status == "fail" for r in results)
        warn = sum(r.status == "warn" for r in results)
        print(f"{len(results)} index(es): {len(results) - bad - warn} ok, {warn} with warnings, {bad} failing",
              file=sys.stderr)
        sys.exit(1 if bad else 0)
    if a.action == "gen-questions":
        from .llm import get_llm
        from .rag.questions import generate_questions

        cfg = sources()
        targets = [cfg.get(a.source)] if a.source else [x for x in cfg.indexes if x.enabled and (
            not a.ws or x.ws == a.ws)]
        if not targets:
            sys.exit("usage: rag gen-questions SOURCE | --ws WS | --all  [--n 50] [--unanswerable 10] [--out f.jsonl]")
        lines: list[str] = []
        for src in targets:
            out = generate_questions(cfg, src, get_llm(), n=a.n, unanswerable=a.unanswerable, workspace=src.ws)
            lines += [json.dumps(x, ensure_ascii=False) for x in out["items"]]
            print(f"{src.name}: {out['answerable']} answerable + {out['unanswerable']} unanswerable "
                  f"(dropped {out['dropped']})", file=sys.stderr)
        text = "\n".join(lines) + ("\n" if lines else "")
        if a.out:
            Path(a.out).write_text(text, encoding="utf-8")
            print(f"wrote {a.out}; review a sample before trusting the numbers", file=sys.stderr)
        else:
            sys.stdout.write(text)
        return
    if a.action == "gate":
        import yaml

        from .config import get_settings
        from .graph import get_graph_store
        from .llm import get_llm
        from .rag.evaluate import EvalItem
        from .rag.gate import gate_check
        from .rag.sources import SourcesFile

        if not (a.candidate and a.file):
            sys.exit("usage: rag gate --candidate new-rag-sources.yaml --file eval.jsonl [--k 8]")
        cand = SourcesFile(**(yaml.safe_load(Path(a.candidate).read_text()) or {}))
        items = [EvalItem(**json.loads(ln)) for ln in Path(a.file).read_text().splitlines() if ln.strip()]
        st = get_settings()
        with session_scope() as s:
            res = gate_check(s, get_graph_store(), get_llm(), sources(), cand, items, k=a.k, sample=a.sample or 10**6,
                             tolerance=st.gate_tolerance, max_lost=st.gate_max_lost)
        if a.json:
            print(json.dumps(res, indent=1))
        else:
            print(("PASS" if res["pass"] else "FAIL: " + "; ".join(res["reasons"])) + f"  ({res['questions']} questions)")
            print(f"  topic recall {res['before']['parent_recall']:.3f} -> {res['after']['parent_recall']:.3f}   "
                  f"silent errors {res['before']['silent_error']:.1%} -> {res['after']['silent_error']:.1%}")
            for x in res["lost"]:
                print(f"  lost: {x['question'][:100]}")
        sys.exit(0 if res["pass"] else 1)
    if a.action == "profile":
        from .rag.profile import format_table, profile_many, summary, to_csv

        cfg = sources()
        targets = [cfg.get(a.source)] if a.source else [x for x in cfg.indexes if x.enabled and (
            not a.ws or x.ws == a.ws)]
        if not targets:
            sys.exit("no matching indexes in rag-sources.yaml")
        res = profile_many(cfg, targets, sample=a.sample or 2000,
                           progress=None if a.json else lambda r: print(f"profiled {r.source}", file=sys.stderr))
        if a.csv:
            Path(a.csv).write_text(to_csv(res))
            print(f"wrote {a.csv}", file=sys.stderr)
        if a.blob:                      # e.g. from the Container Apps Job, so ADF / people pick it up from storage
            from . import blobstore

            try:
                base = blobstore.safe_name("profiles", f"profile-{a.ws or 'all'}-{blobstore.stamp()}")
                up = blobstore.upload(base + ".csv", to_csv(res).encode(), "text/csv")
                blobstore.upload(base + ".json", json.dumps({"summary": summary(res), "indexes": [
                    r.model_dump() for r in res]}, indent=1).encode(), "application/json")
                print(f"uploaded {up['url']} (+ .json)", file=sys.stderr)
            except blobstore.BlobError as e:
                print(f"profile not uploaded: {e}", file=sys.stderr)
                sys.exit(2)
        if a.json:
            print(json.dumps({"summary": summary(res), "indexes": [r.model_dump() for r in res]}, indent=1))
        else:
            print(format_table(res))
        sys.exit(1 if any(r.error for r in res) else 0)
    if a.action == "sync":
        cfg = sources()
        kw = {"extract": a.extract, "limit": a.limit, "auto_approve_threshold": a.auto_approve}
        if a.all:
            if a.ws:                                      # one product line (= one Cosmos graph)
                cfg = cfg.model_copy(update={"indexes": [x for x in cfg.indexes if x.ws == a.ws]})
                if not cfg.indexes:
                    sys.exit(f"no source writes to workspace '{a.ws}'")
            results = sync_all(cfg, ACTOR, progress=_sync_line, **kw)
        elif a.source:
            results = [sync_one(cfg, a.source, ACTOR, progress=_sync_line, **kw)]
        else:
            sys.exit("usage: rag sync <source> | --all")
        for r in results:
            print(json.dumps(r))
        failed = [r for r in results if r.get("error")]
        if failed:                                        # non-zero exit so Container Apps Jobs / ADF see it
            sys.exit(f"{len(failed)} of {len(results)} source(s) failed: {', '.join(r['source'] for r in failed)}")
        return
    if a.action == "retrieve" or (a.action == "eval" and a.retrieve):
        from .graph import get_graph_store
        from .llm import get_llm
        from .rag.retrieve import RetrieveError, RetrieveRequest, retrieve

        cfg = sources()
        if a.action == "eval":
            from .rag.evaluate import EvalItem, run_retrieve_eval

            if not a.file:
                sys.exit("usage: rag eval --retrieve --file eval.jsonl [--k 8] [--no-graph]")
            items = [EvalItem(**json.loads(ln)) for ln in Path(a.file).read_text().splitlines() if ln.strip()]
            with session_scope() as s:
                if a.compare:
                    from .rag.evaluate import compare_retrieval

                    runs = compare_retrieval(s, get_graph_store(), get_llm(), cfg, items, k=a.k)
                else:
                    runs = [run_retrieve_eval(s, get_graph_store(), get_llm(), cfg, items, k=a.k,
                                              use_graph=not a.no_graph, rerank=a.rerank)]
            if a.report:
                from .rag.evaluate import comparison_report

                Path(a.report).write_text(comparison_report(runs), encoding="utf-8")
                print(f"wrote {a.report}", file=sys.stderr)
            if a.json:
                print(json.dumps(runs, indent=1))
                return
            print(f"{len(items)} questions, k={a.k}")
            print(f"  {'mode':28s} {'recall':>7s} {'MRR':>6s} {'topic recall':>12s} {'topic MRR':>9s} {'ms':>6s}")
            for r in runs:
                m = r["results"]
                print(f"  {r['mode']:28s} {m['recall']:7.3f} {m['mrr']:6.3f} {m['parent_recall']:12.3f} "
                      f"{m['parent_mrr']:9.3f} {m['ms']:6.0f}")
            return
        if not a.question:
            sys.exit("usage: rag retrieve -q QUESTION [--product P] [--version V] [--k 8] [--no-graph] [--json]")
        req = RetrieveRequest(question=a.question, product=a.product[0] if a.product else None,
                              version=a.version[0] if a.version else None, k=a.k, use_graph=not a.no_graph,
                              rerank=a.rerank)
        try:
            with session_scope() as s:
                r = retrieve(cfg, req, session=s, store=get_graph_store(), llm=get_llm())
        except RetrieveError as e:
            sys.exit(str(e))
        if a.json:
            print(r.model_dump_json(indent=1))
            return
        sc = r.scope
        print("scope: " + (", ".join(f"{t.product} {t.version} ({t.index})".strip() for t in sc.targets) or
                           f"ambiguous, choose one of: {', '.join(sc.candidates)}"))
        for note in sc.notes + r.stats.get("notes", []):
            print(f"  note: {note}")
        for x in r.results:
            rs = f" rerank {x.rerank_score}" if x.rerank_score is not None else ""
            print(f"\n{x.rank}. [{'+'.join(x.reasons)} fused {x.fused_score}{rs}] {x.breadcrumb or x.title}")
            print(f"   {x.index}  parent {x.parent_id or '-'}  chunks {', '.join(x.chunk_ids)}  hit {', '.join(x.hit_chunk_ids)}")
            if x.url:
                print(f"   {x.url}")
            for fact in x.facts[:3]:
                print(f"   fact: {fact}")
            print("   " + x.text[:300].replace("\n", " ") + ("..." if len(x.text) > 300 else ""))
        cmp = r.stats.get("compare", {})
        if cmp:
            print("\nsource       candidates  in results  avg rerank")
            for lab, v in cmp.items():
                avg = v["avg_rerank"] if v["avg_rerank"] is not None else "-"
                print(f"{lab:12s} {v['candidates']:10d} {v['in_results']:11d}  {avg}")
        print(f"\n{len(r.results)} results in {r.stats['ms'].get('total', 0)} ms", file=sys.stderr)
        return
    if not a.ws:
        sys.exit(f"rag {a.action} needs --ws")
    if a.action == "estimate":
        with session_scope() as s:
            e = estimate(s, a.ws, workers=a.workers)
        for row in e["by_scope"]:
            print(f"  {row['product']:18s} {row['version']:10s} {row['chunks']:>9} chunks {row['chars'] / 1e6:>9.1f} M chars")
        print(f"unique chunks {e['unique_chunks']} ({e['dedup_saving']:.0%} saved by dedup), already extracted "
              f"{e['already_extracted']}\n~{e['est_input_tokens'] / 1e6:.1f} M input + {e['est_output_tokens'] / 1e6:.1f} M "
              f"output tokens -> ~{e['est_hours']} h with {a.workers} worker(s) at {e['assumed_tokens_per_s']:.0f} tok/s")
        return
    if a.action == "extract":
        with session_scope() as s:
            by_doc = scoped_chunks(s, a.ws, products=a.product or None, versions=a.version or None,
                                   latest_only=a.latest)
            if a.max_chunks:
                left, trimmed = a.max_chunks, {}
                for d, cids in by_doc.items():
                    if left <= 0:
                        break
                    trimmed[d], left = cids[:left], left - len(cids[:left])
                by_doc = trimmed
            n = queue_extraction(s, a.ws, by_doc, ACTOR, a.auto_approve)
        print(f"queued {n} extraction jobs for {sum(len(v) for v in by_doc.values())} chunks; "
              "workers process them (docker compose up --scale worker=N)")
        return
    if a.action == "context":
        from .graph import get_graph_store
        from .llm import get_llm
        from .rag.context import ContextRequest, graph_context

        with session_scope() as s:
            r = graph_context(s, get_graph_store(), get_llm(), a.ws,
                              ContextRequest(question=a.question or "", chunk_ids=a.chunk or [],
                                             product=a.product[0] if a.product else None,
                                             version=a.version[0] if a.version else None))
        print(r.prompt or "(no graph facts)")
        for c in r.chunks:
            print(f"  chunk {c.index}:{c.chunk_id}  {'+'.join(c.reasons)}  {c.breadcrumb or c.title}  {c.url}")
        return
    if a.action == "eval":
        from .graph import get_graph_store
        from .llm import get_llm
        from .rag.evaluate import EvalItem, run_eval

        if not a.file:
            sys.exit("usage: rag eval --ws WS --file eval.jsonl [--k 8]")
        items = [EvalItem(**json.loads(ln)) for ln in Path(a.file).read_text().splitlines() if ln.strip()]
        with session_scope() as s:
            res = run_eval(s, get_graph_store(), get_llm(), a.ws, items, k=a.k)
        print(f"{res['questions']} questions, k={res['k']}")
        print(f"  {'mode':16s} {'recall@k':>9s} {'MRR':>7s} {'nDCG@k':>8s}")
        for name, m in res["results"].items():
            mark = "  <- best" if name == res["best"] else ""
            print(f"  {name:16s} {m['recall']:9.3f} {m['mrr']:7.3f} {m['ndcg']:8.3f}{mark}")
        print("set GB_FUSION_GRAPH_WEIGHT to the best g= value (fused = g 1.0)")
        return
    if a.action == "index-entities":
        from .rag.entity_index import ensure_index, push_entities

        ensure_index()
        with session_scope() as s:
            print(f"pushed {push_entities(s, a.ws)} entities to the Azure AI Search entity index")
        return
    if a.action == "cosmos-check":
        from .graph import get_graph_store
        from .graph.base import GraphEdge, GraphNode, edge_id

        st = get_graph_store()
        w = a.ws
        n1, n2 = GraphNode(id="n_ffff0000000000000000001", class_name="Check", name="check A", properties={"k": 1}), \
            GraphNode(id="n_ffff0000000000000000002", class_name="Check", name="check B")
        e = GraphEdge(id=edge_id(w, n1.id, "checks", n2.id), source=n1.id, target=n2.id, relation="checks")
        steps = [("write vertex", lambda: st.upsert_node(w, n1)), ("write vertex", lambda: st.upsert_node(w, n2)),
                 ("merge vertex", lambda: st.upsert_node(w, n1.model_copy(update={"aliases": ["alias A"]}))),
                 ("write edge", lambda: st.upsert_edge(w, e)),
                 ("read", lambda: [x.name for x in st.get_nodes(w, [n1.id, n2.id])]),
                 ("traverse", lambda: len(st.neighborhood(w, [n1.id]).edges)),
                 ("stats", lambda: st.stats(w)["nodes"]),
                 ("delete", lambda: (st.delete_edge(w, e.id), st.delete_node(w, n1.id), st.delete_node(w, n2.id)))]
        for label, fn in steps:
            try:
                print(f"  ok   {label}: {fn()}")
            except Exception as ex:
                sys.exit(f"  FAIL {label}: {ex}")
        print("graph store works")
        return
    sys.exit(f"unknown rag action {a.action}")


def cmd_work(a) -> None:
    from .worker import main as worker_main

    worker_main()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="graphbuilder", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def ws_arg(p):
        p.add_argument("--ws", required=True, help="workspace id")

    def reconcile_args(p):
        p.add_argument("--no-reconcile", action="store_true",
                       help="do not group term variants across sources into families (name-only merge as before)")
        p.add_argument("--glossary", help="YAML/JSON file of abbreviations / synonyms, e.g. ECO: Engineering change order")
        p.add_argument("--similarity-threshold", type=float, default=None,
                       help="merge threshold (default 0.88 with embeddings, 0.90 string similarity)")

    p = sub.add_parser("ingest", help="ingest a folder of documents")
    p.add_argument("folder")
    ws_arg(p)
    p.add_argument("--seed", help="create the workspace with this seed ontology if missing")
    p.add_argument("--create", action="store_true", help="create the workspace if missing (empty ontology)")
    p.add_argument("--no-recursive", action="store_true")
    p.add_argument("--extract", action="store_true", help="queue extraction immediately")
    p.add_argument("--auto-approve", type=float, default=None)
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("induce", help="learn ontology classes/relations from the corpus (consensus)")
    ws_arg(p)
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--chunks-per-round", type=int, default=6)
    p.add_argument("--min-support", type=int, default=2)
    p.add_argument("--apply", action="store_true", help="save as a new ontology version")
    p.add_argument("--seed-rng", type=int, default=None, help="random seed for reproducible sampling")
    p.add_argument("--questions", help="file with real user questions, one per line (# = comment), to guide induction")
    reconcile_args(p)
    p.set_defaults(fn=cmd_induce)

    p = sub.add_parser("extract", help="queue extraction for all ingested documents")
    ws_arg(p)
    p.add_argument("--auto-approve", type=float, default=None,
                   help="auto-commit verified facts with confidence >= this (e.g. 0.9)")
    p.set_defaults(fn=cmd_extract)

    p = sub.add_parser("autobuild", help="folder -> ontology -> graph in one command")
    p.add_argument("folder")
    ws_arg(p)
    p.add_argument("--seed", help="start from a seed ontology (e.g. bfsi); omit to learn from scratch")
    p.add_argument("--library", action="append", default=[],
                   help="also import an open ontology pack first, e.g. --library fibo-loans (repeatable)")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--chunks-per-round", type=int, default=6)
    p.add_argument("--min-support", type=int, default=2)
    p.add_argument("--no-induce", action="store_true", help="skip ontology learning (use the existing one)")
    p.add_argument("--questions", help="file with real user questions, one per line, to guide induction")
    reconcile_args(p)
    p.add_argument("--no-recursive", action="store_true")
    p.add_argument("--auto-approve", type=float, default=0.9)
    p.set_defaults(fn=cmd_autobuild)

    p = sub.add_parser("status", help="progress, review backlog and ETA")
    ws_arg(p)
    p.add_argument("--watch", action="store_true")
    p.add_argument("--interval", type=int, default=30)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("export", help="export the graph (json | ttl | okf bundle)")
    ws_arg(p)
    p.add_argument("--format", choices=["json", "ttl", "okf"], default="ttl")
    p.add_argument("--product", help="okf: only facts found in this product's chunks")
    p.add_argument("--version", help="okf: only facts found in this version's chunks")
    p.add_argument("--limit", type=int, default=100000)
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("library", help="open ontology library: list | import <pack> (FIBO, IOF, SOSA, GS1, schema.org)")
    p.add_argument("action", choices=["list", "import"])
    p.add_argument("pack", nargs="?")
    p.add_argument("--ws")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_library)

    p = sub.add_parser("rebuild-graph", help="replay approved facts into the graph (recovery / migrate to Neptune)")
    ws_arg(p)
    p.add_argument("--clear", action="store_true", help="empty the workspace graph first")
    p.set_defaults(fn=cmd_rebuild)

    p = sub.add_parser("structured", help="database / OpenMetadata -> ontology + R2RML mapping + graph")
    p.add_argument("action", choices=["list", "introspect", "export", "apply", "load"])
    p.add_argument("id", nargs="?", help="mapping project id (export/apply/load)")
    ws_arg(p)
    p.add_argument("--name")
    p.add_argument("--source", help="named connection from GB_SOURCES (passwords stay out of the app DB)")
    p.add_argument("--url", help="password-less SQLAlchemy URL (e.g. sqlite:///bank.db)")
    p.add_argument("--schema", help="database schema to read")
    p.add_argument("--tables", help="comma-separated subset")
    p.add_argument("--om-schema", help="OpenMetadata databaseSchema FQN (uses GB_OPENMETADATA_URL/_TOKEN)")
    p.add_argument("--om-database", help="OpenMetadata database FQN")
    p.add_argument("--base-iri")
    p.add_argument("--llm", action="store_true", help="let the LLM place tables with no matching class")
    p.add_argument("-o", "--output")
    p.add_argument("--limit", type=int, help="rows per table (testing)")
    p.add_argument("--nt", help="write N-Triples to this file instead of loading the graph")
    p.set_defaults(fn=cmd_structured)

    p = sub.add_parser("rag", help="existing RAG indexes (Azure AI Search / OpenSearch) -> graph; graph context")
    p.add_argument("action", choices=["list", "preflight", "sync", "estimate", "extract", "context", "index-entities",
                                      "cosmos-check", "eval", "retrieve", "profile", "gen-questions", "gate"])
    p.add_argument("--no-graph", action="store_true", help="retrieve/eval: index hits only (no graph fusion)")
    p.add_argument("--retrieve", action="store_true", help="eval: score the full retrieval path (rag retrieve)")
    p.add_argument("--rerank", choices=["auto", "off", "semantic", "cohere"],
                   help="retrieve/eval: final judge (default GB_RETRIEVE_RERANK=auto: Cohere when configured)")
    p.add_argument("--compare", action="store_true", help="eval --retrieve: index only vs fused vs fused + rerankers")
    p.add_argument("--report", help="eval --retrieve: write a Markdown A/B report (control vs treatment, per question)")
    p.add_argument("--sample", type=int, help="documents to read per index (preflight 5, profile 2000)")
    p.add_argument("--json", action="store_true", help="preflight/profile: machine-readable output")
    p.add_argument("--csv", help="profile: also write one row per index to this CSV file")
    p.add_argument("--blob", action="store_true", help="profile: also upload CSV + JSON to blob storage")
    p.add_argument("--file")
    p.add_argument("--out", help="gen-questions: JSONL file to write (default: stdout)")
    p.add_argument("--n", type=int, default=50, help="gen-questions: answerable questions per index")
    p.add_argument("--unanswerable", type=int, default=10, help="gen-questions: questions the docs should not answer")
    p.add_argument("--candidate", help="gate: candidate catalog (rag-sources YAML) to check against the current one")
    p.add_argument("--k", type=int, default=8)
    p.add_argument("source", nargs="?")
    p.add_argument("--ws")
    p.add_argument("--all", action="store_true")
    p.add_argument("--extract", action="store_true", help="queue extraction for new chunks after the sync")
    p.add_argument("--limit", type=int, help="pilot: only the first N chunks of each index")
    p.add_argument("--auto-approve", type=float)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--product", action="append")
    p.add_argument("--version", action="append")
    p.add_argument("--latest", action="store_true", help="highest version per product only")
    p.add_argument("--max-chunks", type=int)
    p.add_argument("-q", "--question")
    p.add_argument("--chunk", action="append", help="index:chunk_id the chatbot already retrieved")
    p.set_defaults(fn=cmd_rag)

    p = sub.add_parser("work", help="run a background worker in the foreground")
    p.set_defaults(fn=cmd_work)

    a = ap.parse_args(argv)
    get_engine()  # initialises from GB_DATABASE_URL (reuses an existing engine)
    a.fn(a)


if __name__ == "__main__":
    main()
