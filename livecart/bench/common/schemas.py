"""Load the JSON Schemas in livecart/schemas/ and validate records against them.

Schemas refer to each other by $id (defs.schema.json holds the shared types); the
registry here resolves those references locally, so nothing is fetched.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"
SUFFIX = ".schema.json"


class SchemaError(ValueError):
    """A record didn't match its schema. The message names the record and field."""


def schema_names() -> list[str]:
    """Names of the record schemas (every file except the shared defs)."""
    return sorted(p.name[: -len(SUFFIX)] for p in SCHEMA_DIR.glob(f"*{SUFFIX}") if p.name != f"defs{SUFFIX}")


@cache
def _registry_and_ids() -> tuple[Registry, dict]:
    resources, ids = [], {}
    for path in sorted(SCHEMA_DIR.glob(f"*{SUFFIX}")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        resources.append((schema["$id"], Resource.from_contents(schema)))
        ids[path.name[: -len(SUFFIX)]] = schema
    return Registry().with_resources(resources), ids


@cache
def validator(name: str) -> Draft202012Validator:
    registry, ids = _registry_and_ids()
    if name not in ids or name == "defs":
        raise KeyError(f"no schema named {name!r}; known: {', '.join(schema_names())}")
    return Draft202012Validator(ids[name], registry=registry)


def errors(name: str, record: Any) -> list[str]:
    """Every problem with record, as 'path: message' strings, in a stable order."""
    out = []
    for err in validator(name).iter_errors(record):
        where = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.absolute_path)
        out.append(f"{where}: {err.message}")
    return sorted(out)


def validate(name: str, record: Any, where: str = "record") -> None:
    """Raise SchemaError listing every problem if record doesn't match schema name."""
    problems = errors(name, record)
    if problems:
        raise SchemaError(f"{where} does not match {name}:\n  " + "\n  ".join(problems))


def validate_jsonl(name: str, path: Path) -> int:
    """Validate every line of a JSON Lines file; return the number of records."""
    count = 0
    with open(path, "rb") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            validate(name, json.loads(line), where=f"{Path(path).name} line {lineno}")
            count += 1
    return count


def validate_all(name: str, records: Iterable[Any]) -> None:
    for i, record in enumerate(records):
        validate(name, record, where=f"record {i}")
