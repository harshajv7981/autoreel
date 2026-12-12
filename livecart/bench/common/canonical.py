"""Canonical JSON: the one way every hashed livecart file is written.

Rules (from the P0 plan):
- object keys sorted, no spaces, UTF-8 (no \\u escapes for non-ASCII), LF line ends
- integers only: times are integer milliseconds of media time, scores are integer
  micro-units (0..1_000_000); floats, NaN and Infinity are refused
- booleans, null, strings, lists and objects are allowed; nothing else

The same Python objects therefore always give the same bytes, on any machine.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

INT_MIN = -(2**63)
INT_MAX = 2**63 - 1


class CanonicalError(ValueError):
    """Raised when a value can't be written canonically."""


def _check(value: Any, path: str) -> None:
    if value is None or isinstance(value, bool) or isinstance(value, str):
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:  # lone surrogates
                raise CanonicalError(f"{path}: string is not valid UTF-8 ({exc.reason})") from None
        return
    if isinstance(value, int):
        if not INT_MIN <= value <= INT_MAX:
            raise CanonicalError(f"{path}: integer {value} is outside the signed 64-bit range")
        return
    if isinstance(value, float):
        raise CanonicalError(
            f"{path}: floats are not allowed (got {value!r}); use integer ms or micro-units"
        )
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _check(item, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalError(f"{path}: object keys must be strings (got {key!r})")
            _check(item, f"{path}.{key}")
        return
    raise CanonicalError(f"{path}: type {type(value).__name__} is not allowed")


def dumps(value: Any) -> bytes:
    """Canonical bytes for one JSON value, without a trailing newline."""
    _check(value, "$")
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8")


def dumps_line(value: Any) -> bytes:
    """Canonical bytes for one JSON Lines record, ending in LF."""
    return dumps(value) + b"\n"


def _atomic_write(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def write_json(path: Path, value: Any) -> None:
    """Write one value as a canonical JSON file (one line, LF at the end)."""
    _atomic_write(path, dumps_line(value))


def write_jsonl(path: Path, records: Iterable[Any]) -> None:
    """Write records as canonical JSON Lines, in the order given."""
    _atomic_write(path, b"".join(dumps_line(r) for r in records))


def read_jsonl(path: Path) -> list:
    with open(path, "rb") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
