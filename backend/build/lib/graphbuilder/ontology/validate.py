"""Validation of extracted facts against the active ontology (SHACL-equivalent checks, in-process).

Checks: class exists, property known for class (incl. inherited), datatype coercion, required
properties present, relation exists, domain/range respected (subclass-aware).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from .model import Datatype, Ontology


def coerce(value: Any, datatype: Datatype) -> Any:
    if value is None:
        raise ValueError("null value")
    if datatype == "string":
        return str(value).strip()
    if datatype == "integer":
        if isinstance(value, bool):
            raise ValueError("boolean is not an integer")
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        f = float(value)
        if not f.is_integer():
            raise ValueError(f"{value!r} is not an integer")
        return int(f)
    if datatype == "float":
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        return float(value)
    if datatype == "boolean":
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in {"true", "yes", "y", "1"}:
            return True
        if s in {"false", "no", "n", "0"}:
            return False
        raise ValueError(f"{value!r} is not a boolean")
    if datatype == "date":
        s = str(value).strip()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %B %Y", "%B %d, %Y", "%d %b %Y", "%Y"):
            try:
                d = dt.datetime.strptime(s, fmt).date()
                return d.isoformat() if fmt != "%Y" else s
            except ValueError:
                continue
        raise ValueError(f"{value!r} is not a recognised date (use YYYY-MM-DD)")
    raise ValueError(f"unknown datatype {datatype}")


def validate_entity(
    onto: Ontology, class_name: str, name: str, properties: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Return (coerced_properties, errors)."""
    errors: list[str] = []
    if not name or not name.strip():
        errors.append("entity name is empty")
    if onto.cls(class_name) is None:
        return properties, [*errors, f"unknown class '{class_name}'"]
    allowed = onto.all_properties(class_name)
    out: dict[str, Any] = {}
    for key, val in (properties or {}).items():
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        pdef = allowed.get(key)
        if pdef is None:
            errors.append(f"property '{key}' is not defined for class '{class_name}'")
            continue
        try:
            out[key] = coerce(val, pdef.datatype)
        except (ValueError, TypeError) as e:
            errors.append(f"property '{key}': {e}")
    for pname, pdef in allowed.items():
        if pdef.required and pname not in out:
            errors.append(f"required property '{pname}' missing for class '{class_name}'")
    return out, errors


def validate_relation(onto: Ontology, source_class: str, relation: str, target_class: str) -> list[str]:
    rdef = onto.rel(relation)
    if rdef is None:
        return [f"unknown relation '{relation}'"]
    errors = []
    if onto.cls(source_class) is None:
        errors.append(f"unknown source class '{source_class}'")
    elif not onto.is_a(source_class, rdef.domain):
        errors.append(f"'{relation}' domain is {rdef.domain}, got {source_class}")
    if onto.cls(target_class) is None:
        errors.append(f"unknown target class '{target_class}'")
    elif not onto.is_a(target_class, rdef.range):
        errors.append(f"'{relation}' range is {rdef.range}, got {target_class}")
    return errors
