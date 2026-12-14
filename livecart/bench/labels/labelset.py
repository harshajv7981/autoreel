"""A label set: the files labelers produce for a corpus, in one folder.

    LABELS/
      catalog.jsonl         label-catalog SKUs (label_catalog_sku)
      products.jsonl        product appearances (product_label)
      goals.jsonl           goals, disallowed goals and near misses (goal_label)
      match_results.jsonl   final scores to check goals against (match_result), optional
      second/products.jsonl the second labeler's pass over about 10% of items, optional
      second/goals.jsonl    the same for goals, optional
      splits.json           fit / calibrate / held-out split (label_splits), optional

Labels of licensed footage stay with the corpus, out of the public repository. Every
file is read through its schema, so a bad line is reported with its file and line.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..common import canonical, schemas

FILES = {
    "catalog": ("catalog.jsonl", "label_catalog_sku"),
    "products": ("products.jsonl", "product_label"),
    "goals": ("goals.jsonl", "goal_label"),
    "results": ("match_results.jsonl", "match_result"),
    "second_products": ("second/products.jsonl", "product_label"),
    "second_goals": ("second/goals.jsonl", "goal_label"),
}


@dataclass
class LabelSet:
    root: Path
    catalog: list[dict] = field(default_factory=list)
    products: list[dict] = field(default_factory=list)
    goals: list[dict] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)
    second_products: list[dict] = field(default_factory=list)
    second_goals: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # lines that failed their schema


def load(root: Path, catalog: Path | None = None) -> LabelSet:
    """Read every file that exists. Schema failures go to .problems, not exceptions,
    so one bad line doesn't hide the rest. catalog overrides LABELS/catalog.jsonl."""
    root = Path(root)
    ls = LabelSet(root)
    for attr, (name, schema) in FILES.items():
        path = Path(catalog) if attr == "catalog" and catalog else root / name
        if not path.exists():
            continue
        rows = []
        for i, raw in enumerate(path.read_bytes().splitlines()):
            if not raw.strip():
                continue
            where = f"{name} line {i + 1}"
            try:
                rec = json.loads(raw)
            except ValueError as exc:
                ls.problems.append(f"{where}: not JSON ({exc})")
                continue
            errs = schemas.errors(schema, rec)
            if errs:
                ls.problems.append(f"{where}: {errs[0]}")
                continue
            rows.append(rec)
        setattr(ls, attr, rows)
    return ls


def write_products(root: Path, products: list[dict]) -> None:
    """Rewrite products.jsonl sorted by label_id (the canonical writer replaces it atomically)."""
    canonical.write_jsonl(Path(root) / "products.jsonl", sorted(products, key=lambda r: r["label_id"]))
