"""Optional feature modules: each one owns its tables, API router and job handlers.

Listed here once so the app, the worker and the tests load them the same way. A module that is missing or fails to
import is skipped with a warning; the core keeps working."""

from __future__ import annotations

import importlib
import logging

log = logging.getLogger(__name__)

MODULES = [
    "graphbuilder.connectors.api",      # scheduled connectors (web, RSS, GitHub, Jira, Notion, WebDAV, S3) + push API
    "graphbuilder.temporal.api",        # bitemporal facts, as-of queries, decision ledger
    "graphbuilder.resolution.api",      # entity resolution (name, embedding, model) with undoable merges
    "graphbuilder.reasoning.api",       # ontology axioms -> derived facts, conflict detection
    "graphbuilder.structured.text2sql_api",  # ontology-guided text-to-SQL over mounted databases
]
loaded: dict[str, object] = {}


def load() -> list:
    """Import every available module (registers tables and job handlers) and return their routers."""
    routers = []
    for name in MODULES:
        if name not in loaded:
            try:
                loaded[name] = importlib.import_module(name)
            except ModuleNotFoundError as e:
                if e.name and name.startswith(e.name):
                    continue                      # not built into this deployment
                log.warning("extension %s not loaded: %s", name, e)
                continue
            except Exception:
                log.exception("extension %s failed to load", name)
                continue
        r = getattr(loaded[name], "router", None)
        if r is not None:
            routers.append(r)
    return routers
