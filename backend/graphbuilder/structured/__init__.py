"""Structured data → ontology + R2RML: introspect (OpenMetadata or SQLAlchemy), map, export, materialize."""

from .mapping import Mapping, apply_to_ontology, generate_mapping, suggest_with_llm
from .r2rml import materialize, to_r2rml
from .sources import SchemaSnapshot, from_database, from_openmetadata, redact_url

__all__ = ["Mapping", "SchemaSnapshot", "apply_to_ontology", "from_database", "from_openmetadata",
           "generate_mapping", "materialize", "redact_url", "suggest_with_llm", "to_r2rml"]
