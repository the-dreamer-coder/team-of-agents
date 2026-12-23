"""Zero-dependency JSON Schema (Draft 2020-12 subset) validator for TOA."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "references" / "schemas"

SCHEMA_FILES = {
    "envelope": "envelope.schema.json",
    "verifier": "verifier.schema.json",
    "error_frame": "error_frame.schema.json",
    "event": "event.schema.json",
    "plan": "plan.schema.json",
}

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class SchemaValidationError(ValueError):
    """Raised when a JSON instance fails schema validation."""

    def __init__(self, schema_name: str, errors: list[str]) -> None:
        self.schema_name = schema_name
        self.errors = errors
        super().__init__(
            f"Schema '{schema_name}' validation failed: " + "; ".join(errors)
        )


def load_schema(schema_name: str, schemas_dir: Path | None = None) -> dict[str, Any]:
    """Load a named TOA schema JSON document."""
    filename = SCHEMA_FILES.get(schema_name)
    if not filename:
        valid = ", ".join(sorted(SCHEMA_FILES))
        raise ValueError(f"Unknown schema '{schema_name}'. Expected one of: {valid}")
    base = schemas_dir or SCHEMAS_DIR
    path = base / filename
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def _is_valid_datetime(value: str) -> bool:
    if not _RFC3339_RE.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        datetime.fromisoformat(normalized)
        return True
    except ValueError:
        return False


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported $ref '{ref}' (only local '#/' refs supported)")
    target: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(target, dict) or part not in target:
            raise ValueError(f"Unresolvable $ref '{ref}'")
        target = target[part]
    if not isinstance(target, dict):
        raise ValueError(f"$ref '{ref}' did not resolve to an object schema")
    return target


def _validate_node(
    instance: Any,
    schema: dict[str, Any],
    root: dict[str, Any],
    path: str,
    errors: list[str],
) -> None:
    if "$ref" in schema:
        _validate_node(instance, _resolve_ref(schema["$ref"], root), root, path, errors)
        return

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected constant {schema['const']!r}, got {instance!r}")
        return

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in enum {schema['enum']!r}")
        return

    if "type" in schema:
        expected_types = (
            schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        )
        if not any(_matches_type(instance, t) for t in expected_types):
            errors.append(
                f"{path}: expected type {expected_types}, got {type(instance).__name__}"
            )
            return

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(
                f"{path}: length {len(instance)} < minLength {schema['minLength']}"
            )
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(
                f"{path}: length {len(instance)} > maxLength {schema['maxLength']}"
            )
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
        if schema.get("format") == "date-time" and not _is_valid_datetime(instance):
            errors.append(f"{path}: invalid RFC 3339 date-time {instance!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: value {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: value {instance} > maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(
                f"{path}: value {instance} <= exclusiveMinimum {schema['exclusiveMinimum']}"
            )
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            errors.append(
                f"{path}: value {instance} >= exclusiveMaximum {schema['exclusiveMaximum']}"
            )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(
                f"{path}: item count {len(instance)} < minItems {schema['minItems']}"
            )
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(
                f"{path}: item count {len(instance)} > maxItems {schema['maxItems']}"
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                _validate_node(item, item_schema, root, f"{path}[{idx}]", errors)

    if isinstance(instance, dict):
        for req in schema.get("required", []):
            if req not in instance:
                errors.append(f"{path}: missing required property '{req}'")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, val in instance.items():
            if key in props:
                _validate_node(val, props[key], root, f"{path}.{key}", errors)
            elif additional is False:
                errors.append(f"{path}: unexpected additional property '{key}'")
            elif isinstance(additional, dict):
                _validate_node(val, additional, root, f"{path}.{key}", errors)


def validate_instance(
    schema_name: str, instance: Any, schemas_dir: Path | None = None
) -> list[str]:
    """Validate an instance and return a list of error messages (empty if valid)."""
    schema = load_schema(schema_name, schemas_dir=schemas_dir)
    errors: list[str] = []
    _validate_node(instance, schema, schema, "$", errors)
    return errors


def assert_valid(
    schema_name: str, instance: Any, schemas_dir: Path | None = None
) -> None:
    """Validate an instance and raise SchemaValidationError if invalid."""
    errors = validate_instance(schema_name, instance, schemas_dir=schemas_dir)
    if errors:
        raise SchemaValidationError(schema_name, errors)
