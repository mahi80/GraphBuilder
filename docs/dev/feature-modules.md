# Feature modules: shared rules (read before building one)

OntologyBuilder (`backend/graphbuilder`, FastAPI + SQLAlchemy + PostgreSQL/SQLite, graph in Gremlin stores) is gaining
the capabilities of the open-source "Utopia" knowledge system. Each capability is a **feature module** built by a
different engineer **at the same time in the same working tree**, so file ownership is strict.

## Rules

1. **Own files only.** Create your package / files as named in your brief. Do NOT edit shared files:
   `db.py`, `main.py`, `api.py`, `api_rag.py`, `api_admin.py`, `jobs.py`, `cli.py`, `config.py`, `pyproject.toml`,
   `extensions.py`, `tests/conftest.py`, the frontend, README, or another module's files, unless your brief
   explicitly gives you a file. If you need a change in a shared file, list it in your report
   ("WIRING NEEDED: file, exact change") and work around it meanwhile.
2. **Tables** live in your module: `from ..db import Base` and declare models there (prefix table names with your
   module, e.g. `conn_`, `temporal_`). They are created automatically: `graphbuilder/extensions.py` imports your
   `<module>.api` (already listed there) before `create_all`. Use `String`/`JSON`/`DateTime(timezone=True)` like
   `db.py`; ids via `db.new_id`, times via `db.now`.
3. **API**: your `api.py` exposes `router = APIRouter(prefix="/api", tags=[...])`. Follow `api_admin.py` /
   `api_rag.py` for style: `Depends(get_session)`, `Depends(require("viewer"|"editor"|"reviewer"|"admin"))`,
   workspace routes under `/workspaces/{ws}/...` using the `workspace` dependency from `api.py`
   (`from .api import workspace, store_dep`), `audit(s, ws, principal.sub, "action", "type", "id", **meta)` for
   every change, `HTTPException` with plain-language messages.
4. **Background work**: register a handler at import time: `from .. import jobs; jobs.HANDLERS["<kind>"] = fn`
   where `fn(job: Job) -> dict`; enqueue with `jobs.enqueue(s, ws, "<kind>", params, actor)`. Tests run queued jobs
   with `jobs.drain()`.
5. **Settings**: read your own environment variables with a small pydantic-settings class or `os.environ` inside
   your module (prefix `GB_`); do not edit `config.py`. Never store secrets (tokens, passwords) in the database:
   store the NAME of an environment variable and read the value at run time (pattern: `api_key_env` in
   `rag/sources.py`).
6. **LLM**: `from ..llm import get_llm`; `llm.structured(system, user, PydanticModel, purpose="...",
   workspace_id=ws)` returns a validated model; `llm.embed(texts)` returns vectors. Tests use
   `from graphbuilder.llm import FakeLLM, set_llm` with handlers keyed by schema class name (see
   `tests/test_prep_gate.py`). Features must degrade gracefully without an LLM where possible.
7. **HTTP**: `httpx` with `graphbuilder.http_retry` (`http_retry.request`, `http_retry.post`,
   `http_retry.shared_client`); every client function takes an optional `client: httpx.Client` so tests inject
   `httpx.MockTransport`. No network in tests.
8. **Graph**: read/write through the `GraphStore` interface (`graph/base.py`: `upsert_node`, `upsert_edge`,
   `get_node`, `neighborhood`, `delete_*`, ...), obtained with `get_graph_store()` / `store_dep`. Facts reach the
   graph only via review (`pipeline/review.py`: Candidates → approve). PostgreSQL is the system of record.
9. **Quality**: Python 3.11+, type hints, ruff clean (`line-length 130`), no new dependency unless essential (pure
   Python preferred; lazy-import optional ones and fail with a clear message). List every new dependency in your
   report ("DEPENDENCY: name>=x, why"). Install into the shared venv only with
   `uv pip install --python /home/claude/plm/backend/.venv/bin/python <pkg>`.
10. **Tests**: new files `backend/tests/test_<module>*.py`, behaviour-level (API through the `client` fixture,
    error paths, permissions), target ≥ 90 % line coverage of your module. Run ONLY like this (others are running
    tests in the same tree):
    `cd /home/claude/graphbuilder/backend && COVERAGE_FILE=/tmp/cov_<module> /home/claude/plm/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_<module>*.py --cov=graphbuilder.<module> --cov-report=term-missing`
    and lint with `/home/claude/plm/backend/.venv/bin/python -m ruff check graphbuilder/<module> tests/test_<module>*.py`.
    Before finishing, run the whole suite once with `--no-cov` to check you broke nothing (ignore failures that are
    clearly in another module's new files; name them in your report).
11. **Docs**: write `docs/features/<module>.md` (what it does, how to use it: API table with example requests and
    responses, settings, limits). The UI is built later from this document, so the API contract must be exact.
12. Do NOT `git commit`, `git push`, `git stash`, or `git checkout` anything.

## Report (under 350 words)

Files created; API routes; tables; WIRING NEEDED; DEPENDENCY; test count and coverage; known gaps, stated plainly.
