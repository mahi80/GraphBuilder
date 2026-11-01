"""Build monitor agent — watches every workspace while ontologies and graphs are being built.

Loop (runs inside the worker every GB_MONITOR_INTERVAL_S, or on demand via the API):

  observe   → read jobs, documents, candidates, LLM calls, ontology versions, LLM endpoint status
  detect    → rule-based checks produce Findings (each with a stable fingerprint)
  diagnose  → for NEW warning/critical findings, ask the LLM (purpose "monitor") for a short root-cause note
  act       → safe automatic fixes (GB_MONITOR_AUTOFIX): requeue stalled jobs, retry transient failures,
              pause auto-approve when hallucinations spike
  notify    → upsert Alerts (deduplicated), auto-resolve alerts whose problem cleared, post to a webhook

Everything the monitor does is written to the audit log as actor "agent:monitor".
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .config import get_settings
from .db import (
    Alert,
    Candidate,
    Document,
    Job,
    LlmCall,
    OntologyVersion,
    Workspace,
    audit,
    get_flag,
    now,
    session_scope,
    set_flag,
)

log = logging.getLogger(__name__)
ACTOR = "agent:monitor"


@dataclass
class Finding:
    kind: str
    severity: str  # info | warning | critical
    title: str
    suggestion: str
    fingerprint: str
    detail: dict[str, Any] = field(default_factory=dict)
    fix: str | None = None  # name of a safe auto-fix to apply


# ── diagnosis rules for error text ──────────────────────────────────────────
ERROR_HINTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"cannot reach Ollama|ollama serve|Connection refused|ConnectError", re.I),
     "The LLM endpoint is unreachable. Start `ollama serve` (OLLAMA_HOST=0.0.0.0 for Docker) or check GB_*_BASE_URL."),
    (re.compile(r"not found.*ollama pull|model .* not found", re.I),
     "A routed model isn't installed. Run `ollama pull <model>` or change GB_LLM_MODEL_ROUTES to a model from `ollama list`."),
    (re.compile(r"HTTP 401|HTTP 403|invalid.*api[-_ ]?key|Unauthorized", re.I),
     "The LLM provider rejected the credentials. Check the API key / Entra ID role (Cognitive Services OpenAI User)."),
    (re.compile(r"HTTP 429|rate limit|quota", re.I),
     "The provider is rate-limiting. Lower worker count, raise quota, or route bulk extraction to a local model."),
    (re.compile(r"no ontology", re.I),
     "The workspace has no ontology. Load a seed, import a library pack (Ontology → Library) or run Learn from documents."),
    (re.compile(r"schema validation|JSONDecodeError|invalid", re.I),
     "The model keeps returning invalid JSON. Use a stronger extraction model (e.g. qwen2.5:14b or a frontier model) "
     "or reduce GB_CHUNK_SIZE."),
    (re.compile(r"timeout|timed out|ReadTimeout", re.I),
     "LLM calls are timing out. Raise GB_LLM_TIMEOUT_S, use a smaller model, or reduce GB_CHUNK_SIZE."),
    (re.compile(r"no extractable text|scanned", re.I),
     "The PDF has no text layer. Run OCR first (e.g. ocrmypdf) and re-upload."),
]
TRANSIENT = re.compile(r"timeout|timed out|Connection|ConnectError|HTTP 5\d\d|HTTP 429|temporar", re.I)


def hint_for(text: str) -> str:
    for rx, hint in ERROR_HINTS:
        if rx.search(text or ""):
            return hint
    return "Check the worker logs for the full error and retry the job."


def _ago(minutes: float) -> dt.datetime:
    return now() - dt.timedelta(minutes=minutes)


def _aware(d: dt.datetime | None) -> dt.datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.UTC)


# ── detect ───────────────────────────────────────────────────────────────────
def check_jobs(s: Session, ws: str) -> list[Finding]:
    out: list[Finding] = []
    failed = s.scalars(select(Job).where(Job.workspace_id == ws, Job.status == "failed",
                                         Job.updated_at >= _ago(24 * 60)).order_by(Job.updated_at.desc())).all()
    for j in failed[:20]:
        first = (j.error or "").splitlines()[0][:300]
        out.append(Finding(
            "job_failed", "critical", f"{j.kind} job failed: {first or 'unknown error'}", hint_for(j.error),
            f"job_failed:{j.id}", {"job_id": j.id, "kind": j.kind, "error": first, "params": j.params},
            fix="retry_transient" if TRANSIENT.search(j.error or "") else None))
    stalled = s.scalars(select(Job).where(Job.workspace_id == ws, Job.status == "running",
                                          Job.updated_at < _ago(15))).all()
    for j in stalled:
        out.append(Finding(
            "job_stalled", "warning", f"{j.kind} job has made no progress for 15+ minutes",
            "The worker may have crashed or an LLM call is hanging. The monitor will requeue it; check the worker logs.",
            f"job_stalled:{j.id}", {"job_id": j.id, "worker": j.worker, "progress": j.progress}, fix="requeue_stalled"))
    return out


def check_llm(s: Session, ws: str) -> list[Finding]:
    rows = s.execute(select(LlmCall.purpose, LlmCall.model, LlmCall.ok, LlmCall.latency_ms)
                     .where(LlmCall.workspace_id == ws, LlmCall.created_at >= _ago(30))).all()
    out: list[Finding] = []
    if len(rows) >= 5:
        bad = [r for r in rows if not r.ok]
        rate = len(bad) / len(rows)
        if rate >= 0.3:
            by = Counter(f"{r.purpose} on {r.model}" for r in bad).most_common(3)
            out.append(Finding(
                "llm_errors", "critical" if rate >= 0.6 else "warning",
                f"{rate:.0%} of LLM calls failed in the last 30 min",
                "Usually invalid JSON from a small model or an unreachable endpoint. Check /api/llm, then consider a "
                "stronger model for the failing task.",
                "llm_errors", {"calls": len(rows), "failed": len(bad), "top": by}))
        slow = sorted(r.latency_ms for r in rows if r.ok and r.purpose == "extract")
        if len(slow) >= 5 and slow[len(slow) // 2] > 90_000:
            out.append(Finding(
                "llm_slow", "info", f"Extraction is slow: median {slow[len(slow) // 2] / 1000:.0f}s per chunk",
                "Use a smaller/faster extraction model, lower GB_CHUNK_SIZE, or add workers / GPU.",
                "llm_slow", {"median_ms": slow[len(slow) // 2]}))
    return out


def check_quality(s: Session, ws: str, auto_threshold: float | None) -> list[Finding]:
    out: list[Finding] = []
    recent = s.execute(select(Candidate.evidence_verified, Candidate.errors, Candidate.kind, Candidate.payload)
                       .where(Candidate.workspace_id == ws, Candidate.created_at >= _ago(120))).all()
    if len(recent) >= 20:
        unverified = sum(1 for r in recent if not r.evidence_verified) / len(recent)
        if unverified >= 0.35:
            out.append(Finding(
                "hallucination_spike", "warning",
                f"{unverified:.0%} of recent facts quote evidence that isn't in the source",
                "The model is inventing or paraphrasing evidence. Use a stronger extraction model or smaller chunks. "
                "Auto-approve stays paused until you resume it.",
                "hallucination_spike", {"recent": len(recent), "unverified_rate": round(unverified, 2)},
                fix="pause_auto_approve" if auto_threshold is not None else None))
        invalid = sum(1 for r in recent if r.errors) / len(recent)
        if invalid >= 0.4:
            out.append(Finding(
                "invalid_spike", "warning", f"{invalid:.0%} of recent facts break the ontology",
                "The ontology doesn't fit these documents. See the 'Ontology gap' alerts, or import a library pack / "
                "run Learn from documents.", "invalid_spike", {"recent": len(recent), "invalid_rate": round(invalid, 2)}))
    # ontology gaps: the model keeps proposing the same unknown class / relation / domain-range violation
    errs = [e for e in s.scalars(select(Candidate.errors).where(
        Candidate.workspace_id == ws, Candidate.status == "pending").limit(5000)).all() if e]
    pat = Counter()
    for lst in errs:
        for e in lst or []:
            m = re.search(r"unknown (class|relation) '([^']+)'", e)
            if m:
                pat[f"unknown {m.group(1)} '{m.group(2)}'"] += 1
            m = re.search(r"'(\w+)' (domain|range) is (\w+), got (\w+)", e)
            if m:
                pat[f"'{m.group(1)}' {m.group(2)} is {m.group(3)} but documents use {m.group(4)}"] += 1
    for p, n in pat.most_common(5):
        if n >= 5:
            out.append(Finding(
                "ontology_gap", "warning", f"Ontology gap: {p} ({n} facts blocked)",
                "Add the missing class/relation (Ontology → Edit, Library or Learn from documents) or widen the "
                "relation's domain/range; then the pending facts can be approved.", f"ontology_gap:{p}",
                {"pattern": p, "blocked": n}))
    return out


def check_documents(s: Session, ws: str) -> list[Finding]:
    out: list[Finding] = []
    failed = s.scalars(select(Document).where(Document.workspace_id == ws, Document.status == "failed")).all()
    if failed:
        out.append(Finding(
            "documents_failed", "warning", f"{len(failed)} document(s) failed to process",
            hint_for(" ".join(d.error for d in failed[:5])), "documents_failed",
            {"documents": [{"id": d.id, "filename": d.filename, "error": d.error[:200]} for d in failed[:10]]}))
    done = s.execute(select(Document.id, Document.filename, Document.n_chunks).where(
        Document.workspace_id == ws, Document.status == "done", Document.n_chunks >= 3)).all()
    if done:
        counts = dict(s.execute(select(Candidate.document_id, func.count()).where(
            Candidate.workspace_id == ws, Candidate.document_id.in_([d.id for d in done]))
            .group_by(Candidate.document_id)).all())
        extracted_ids = {(p or {}).get("document_id") for p in s.scalars(select(Job.params).where(
            Job.workspace_id == ws, Job.kind == "extract_document", Job.status == "done")).all()}
        extracted = [d for d in done if d.id in extracted_ids]
        zero = [d for d in extracted if not counts.get(d.id)]
        if zero and len(zero) >= max(1, len(extracted) // 5):
            out.append(Finding(
                "zero_yield", "warning", f"{len(zero)} processed document(s) produced no facts",
                "The ontology probably doesn't cover these documents. Import a matching library pack or run "
                "Learn from documents on them.", "zero_yield",
                {"documents": [d.filename for d in zero[:10]], "of": len(extracted)}))
    return out


def check_ontology(s: Session, ws: str) -> list[Finding]:
    out: list[Finding] = []
    vs = s.scalars(select(OntologyVersion).where(OntologyVersion.workspace_id == ws)
                   .order_by(OntologyVersion.version.desc()).limit(2)).all()
    if not vs:
        n_docs = s.scalar(select(func.count()).select_from(Document).where(Document.workspace_id == ws))
        if n_docs:
            out.append(Finding("no_ontology", "critical", "Documents were added but the workspace has no ontology",
                               "Load a seed, import a library pack, or run Learn from documents before extracting.",
                               "no_ontology"))
        return out
    if len(vs) == 2:
        new, old = len(vs[0].body.get("classes", [])), len(vs[1].body.get("classes", []))
        if old >= 20 and new < old * 0.5:
            out.append(Finding(
                "ontology_shrank", "critical",
                f"Ontology v{vs[0].version} has {new} classes, down from {old} in v{vs[1].version}",
                f"Was this an accidental 'replace'? Restore v{vs[1].version} from Ontology → Versions if so.",
                f"ontology_shrank:{vs[0].version}", {"from": old, "to": new, "restore_version": vs[1].version}))
    last = s.scalars(select(Job).where(Job.workspace_id == ws, Job.kind.in_(["induce_ontology", "autobuild"]),
                                       Job.status == "done").order_by(Job.updated_at.desc()).limit(1)).first()
    if last:
        r = last.result.get("induce", last.result) if last.kind == "autobuild" else last.result
        prop = (r or {}).get("proposal") or {}
        if r and not prop.get("classes") and len(r.get("rejected_low_support", [])) >= 3:
            out.append(Finding(
                "induction_no_consensus", "warning",
                f"Ontology learning found no consensus ({len(r['rejected_low_support'])} ideas below min support)",
                "Increase rounds, lower min_support, or use a stronger model for the 'schema' task.",
                f"induction_no_consensus:{last.id}", {"job_id": last.id, "rejected": r["rejected_low_support"][:10]}))
    return out


def check_graph_sync(s: Session, ws: str) -> list[Finding]:
    """Approved facts exist but the graph is (nearly) empty: the graph volume was lost or the backend switched."""
    from .graph import get_graph_store

    approved = s.scalar(select(func.count()).select_from(Candidate).where(
        Candidate.workspace_id == ws, Candidate.status == "approved", Candidate.kind == "entity")) or 0
    if approved < 5:
        return []
    running = s.scalar(select(func.count()).select_from(Job).where(
        Job.workspace_id == ws, Job.kind == "rebuild_graph", Job.status.in_(["queued", "running"]))) or 0
    try:
        nodes = get_graph_store().stats(ws).get("nodes", 0)
    except Exception:
        return []   # graph unreachable is reported by the endpoint / job checks
    if nodes >= approved * 0.5 or running:
        return []
    return [Finding("graph_out_of_sync", "critical",
                    f"Graph has {nodes} nodes but {approved} entities are approved",
                    "The graph store lost data (e.g. a recreated Gremlin volume) or the graph backend changed. "
                    "Rebuild it from the approved facts: Graph → Rebuild, or `cli rebuild-graph --ws <ws>`.",
                    f"graph_sync:{ws}", {"nodes": nodes, "approved": approved}, fix="rebuild_graph")]


def check_backlog(s: Session, ws: str) -> list[Finding]:
    pending = s.scalar(select(func.count()).select_from(Candidate).where(
        Candidate.workspace_id == ws, Candidate.status == "pending")) or 0
    if pending >= 500:
        return [Finding("review_backlog", "info", f"{pending} facts are waiting for review",
                        "Use 'Select clean' + Approve, or set an auto-approve threshold (e.g. 0.9) for verified facts.",
                        "review_backlog", {"pending": pending})]
    return []


def check_llm_endpoint() -> list[Finding]:
    from .llm import get_llm

    llm = get_llm()
    if not hasattr(llm, "list_models"):
        return []
    try:
        names = {m["name"] for m in llm.list_models()}
    except Exception as e:
        return [Finding("llm_unreachable", "critical", "The local LLM endpoint (Ollama) is unreachable",
                        hint_for(str(e) + " ConnectError"), "llm_unreachable", {"error": str(e)[:200]})]
    from .llm.providers import split_route

    st = get_settings()
    missing = []
    for p in ("extract", "schema", "nlquery", "chat"):
        prov, name = split_route(llm.model_for(p))
        if (prov or st.llm_provider) == "ollama" and name not in names and f"{name}:latest" not in names:
            missing.append(name)
    if missing:
        return [Finding("models_missing", "critical", f"Routed model(s) not installed: {', '.join(sorted(set(missing)))}",
                        "Run `ollama pull <model>` or point GB_LLM_MODEL_ROUTES at a model from `ollama list`.",
                        "models_missing", {"missing": sorted(set(missing))})]
    return []


# ── act ──────────────────────────────────────────────────────────────────────
def apply_fix(s: Session, ws: str, f: Finding) -> str:
    if f.fix == "requeue_stalled":
        n = s.execute(update(Job).where(Job.id == f.detail["job_id"], Job.status == "running")
                      .values(status="queued", worker="")).rowcount
        return "Requeued the stalled job." if n else ""
    if f.fix == "retry_transient":
        j = s.get(Job, f.detail["job_id"])
        if j and j.status == "failed" and (j.result or {}).get("monitor_retries", 0) < 1:
            j.status, j.error = "queued", ""
            j.result = {**(j.result or {}), "monitor_retries": 1}
            return "Transient error — retried the job once automatically."
        return ""
    if f.fix == "rebuild_graph":
        from .jobs import enqueue

        enqueue(s, ws, "rebuild_graph", {"clear": False}, ACTOR)
        return "Queued a graph rebuild from the approved facts."
    if f.fix == "pause_auto_approve":
        if not get_flag(s, ws, "auto_approve_paused"):
            set_flag(s, ws, "auto_approve_paused", {"reason": f.title, "at": now().isoformat()})
            return "Paused auto-approve for this workspace; new facts go to Review until you resume it."
        return ""
    return ""


# ── diagnose ─────────────────────────────────────────────────────────────────
DIAG_SYSTEM = """You are the build monitor of a knowledge-graph platform. Given one detected problem and its
details, write a 2-3 sentence plain-English root-cause analysis and the single most useful next action.
Do not invent facts beyond the details given."""


def diagnose(f: Finding, ws: str) -> str:
    st = get_settings()
    if not st.monitor_llm_diagnosis or st.llm_provider == "fake" or f.severity == "info":
        return ""
    try:
        from .llm import get_llm

        return get_llm().text(DIAG_SYSTEM, f"PROBLEM: {f.title}\nDETAILS: {f.detail}\nRULE HINT: {f.suggestion}",
                              purpose="monitor", workspace_id=ws, max_tokens=250).strip()[:1200]
    except Exception as e:  # the monitor must never fail because the LLM is down
        log.info("monitor diagnosis skipped: %s", e)
        return ""


# ── notify ───────────────────────────────────────────────────────────────────
def notify(alert: Alert) -> None:
    url = get_settings().alert_webhook_url
    if not url or alert.severity == "info":
        return
    icon = "🔴" if alert.severity == "critical" else "🟠"
    text = f"{icon} GraphBuilder [{alert.workspace_id}] {alert.title}\n→ {alert.suggestion}"
    if alert.auto_action:
        text += f"\n✔ {alert.auto_action}"
    try:
        httpx.post(url, json={"text": text}, timeout=10)
    except Exception as e:
        log.warning("alert webhook failed: %s", e)


# ── loop ─────────────────────────────────────────────────────────────────────
def run_workspace(ws: str, *, endpoint_findings: list[Finding] | None = None) -> dict[str, Any]:
    st = get_settings()
    new_alerts: list[Alert] = []
    with session_scope() as s:
        paused = get_flag(s, ws, "auto_approve_paused")
        threshold = None if paused else st.auto_approve_threshold
        # per-job thresholds (bulk autobuild) count as "auto-approve active"
        if threshold is None and not paused:
            recent = s.scalars(select(Job.params).where(Job.workspace_id == ws, Job.kind == "extract_document",
                                                        Job.status.in_(["queued", "running"])).limit(50)).all()
            threshold = next((p.get("auto_approve_threshold") for p in recent
                              if p.get("auto_approve_threshold") is not None), None)
        findings = [*check_jobs(s, ws), *check_llm(s, ws), *check_quality(s, ws, threshold),
                    *check_documents(s, ws), *check_ontology(s, ws), *check_backlog(s, ws), *check_graph_sync(s, ws),
                    *(endpoint_findings or [])]
        seen = set()
        for f in findings:
            seen.add(f.fingerprint)
            a = s.scalars(select(Alert).where(Alert.workspace_id == ws, Alert.fingerprint == f.fingerprint,
                                              Alert.status != "resolved")).first()
            action = apply_fix(s, ws, f) if (st.monitor_autofix and f.fix) else ""
            if a:
                a.count += 1
                a.last_seen, a.title, a.detail = now(), f.title, f.detail
                if action:
                    a.auto_action = action
            else:
                a = Alert(workspace_id=ws, fingerprint=f.fingerprint, kind=f.kind, severity=f.severity, title=f.title,
                          detail=f.detail, suggestion=f.suggestion, auto_action=action)
                s.add(a)
                new_alerts.append(a)
            if action:
                audit(s, ws, ACTOR, "monitor.autofix", f.kind, f.fingerprint[:64], fix=action)
        # auto-resolve alerts whose condition cleared (endpoint alerts only when that check ran)
        for a in s.scalars(select(Alert).where(Alert.workspace_id == ws, Alert.status != "resolved")).all():
            if a.fingerprint not in seen and (endpoint_findings is not None
                                              or a.kind not in ("llm_unreachable", "models_missing")):
                a.status, a.resolved_at = "resolved", now()
        s.flush()
        ids = [a.id for a in new_alerts]
    # diagnosis + notification outside the DB transaction (LLM / network calls)
    for aid in ids:
        with session_scope() as s:
            a = s.get(Alert, aid)
            f = Finding(a.kind, a.severity, a.title, a.suggestion, a.fingerprint, a.detail)
            a.diagnosis = diagnose(f, ws)
            audit(s, ws, ACTOR, "monitor.alert", a.kind, a.id, severity=a.severity, title=a.title)
            s.flush()
            notify(a)
    return {"findings": len(findings), "new_alerts": len(ids)}


def run_all() -> dict[str, Any]:
    from .jobs import requeue_stale

    requeue_stale(1800)
    endpoint = check_llm_endpoint()
    with session_scope() as s:
        wss = s.scalars(select(Workspace.id)).all()
    return {ws: run_workspace(ws, endpoint_findings=endpoint) for ws in wss}
