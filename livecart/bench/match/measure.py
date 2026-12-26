"""Measure matching on real photos: how often it names the right product, and how often it should have said nothing.

    python -m livecart.bench.match.measure PHOTOS_DIR

PHOTOS_DIR is made by photos.py and embed.py, with text.json from ocr.swift and same.json from
verify.py used if they are there. Each product's photographers are split: some fill the catalog, the rest are
questions, so a question is never from the same shoot as its answer.
Every question is asked twice, once with its product in the catalog and once with it taken
out, when the only right answer is "no match". P(correct) for a product's questions always
comes from a calibrator that never saw that product.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

from .matcher import MIN_MARGIN, TAU, Calibrator, Catalog, accept, rank

CATALOG_PHOTOS = 4
FOLDS = 5
NAMES = Path(__file__).with_name("names.json")  # product -> [brand, model]


def _h(text: str) -> int:
    return int(hashlib.sha256(text.encode()).hexdigest()[:12], 16)


def split(photos: list[dict], seed: str = "") -> np.ndarray:
    """True for the photos that go in the catalog: whole photographers, until a product has enough."""
    out = np.zeros(len(photos), bool)
    for sku in {p["sku_id"] for p in photos}:
        mine = [i for i, p in enumerate(photos) if p["sku_id"] == sku]
        for author in sorted({photos[i]["author"] for i in mine}, key=lambda a: _h(seed + a)):
            if out[mine].sum() >= CATALOG_PHOTOS:
                break
            out[[i for i in mine if photos[i]["author"] == author]] = True
    return out


def ece(p: np.ndarray, correct: np.ndarray, bins: int = 10) -> float:
    """Expected calibration error: how far the stated chances are from what happened."""
    at = np.minimum((p * bins).astype(int), bins - 1)
    return float(sum(abs(p[at == b].mean() - correct[at == b].mean()) * (at == b).mean() for b in np.unique(at)))


def ask(photos: list[dict], v: np.ndarray, text: dict[str, list[str]] | None = None,
        names: dict[str, list[str]] | None = None, seed: str = "",
        same: dict[str, float] | None = None) -> tuple[np.ndarray, list, list[bool]]:
    """Every question put to the matcher: which photos were the catalog, the answers as (photo, was its
    product in the catalog, best candidate, the two files to compare), and that flag where there was no candidate.
    `same` is the vision model's answers for those pairs."""
    sku = np.array([p["sku_id"] for p in photos])
    cls = np.array([p["class"] for p in photos])
    in_cat = split(photos, seed)
    of = np.flatnonzero(in_cat)
    cat = Catalog(sku[in_cat], cls[in_cat], v[in_cat], names or {})
    rows, silent = [], []
    for i in np.flatnonzero(~in_cat):
        for known in (True, False):
            lines = text.get(photos[i]["file"], []) if text else []
            best = rank(cat, cls[i], v[i], without=None if known else sku[i], text=lines)
            if best is None:
                silent.append(known)
            else:
                rows.append((i, known, best, f"{photos[i]['file']}|{photos[of[best.photo]]['file']}"))
    if same:
        for r in rows:
            r[2].same = same[r[3]]
    return in_cat, rows, silent


def measure(photos: list[dict], v: np.ndarray, text: dict[str, list[str]] | None = None,
            names: dict[str, list[str]] | None = None, same: dict[str, float] | None = None, seed: str = "") -> dict:
    sku = np.array([p["sku_id"] for p in photos])
    cls = np.array([p["class"] for p in photos])
    in_cat, rows, silent = ask(photos, v, text, names, seed, same)
    known = np.array([r[1] for r in rows])
    correct = np.array([r[2].sku == sku[r[0]] for r in rows])
    feats = np.array([r[2].features for r in rows])
    order = {k: n % FOLDS for n, k in enumerate(sorted(set(sku), key=lambda k: _h(seed + k)))}
    fold = np.array([order[sku[r[0]]] for r in rows])
    p = np.zeros(len(rows))
    for f in np.unique(fold):
        p[fold == f] = Calibrator(feats[fold != f], correct[fold != f]).p(feats[fold == f])
    asked = int(known.sum()) + sum(silent)
    yes = accept(p, feats[:, 1])

    def pairs(which) -> dict[str, int]:
        """Real product -> the one it was taken for, most common first."""
        return dict(Counter(f"{sku[r[0]]} -> {r[2].sku}" for r, w in zip(rows, which, strict=True) if w).most_common())

    return {
        "products": len(set(sku)), "catalog_photos": int(in_cat.sum()), "questions": asked,
        "no_candidate": sum(silent), "no_candidate_when_absent": len(silent) - sum(silent),
        "top1": float(correct[known].sum() / asked),
        "top1_by_class": {c: [int(correct[m].sum()), int(m.sum())] for c in sorted(set(cls))
                          if (m := known & np.array([cls[r[0]] == c for r in rows])).any()},
        "named": int(yes.sum()), "named_wrong": int((yes & ~correct).sum()),
        "named_when_absent": int((yes & ~known).sum()),
        "precision": float(correct[yes].mean()) if yes.any() else None,
        "coverage": float((yes & known).sum() / asked),
        "ece": ece(p, correct),
        "by_tau": {str(t): [int((a := accept(p, feats[:, 1], t)).sum()), int((a & ~correct).sum())]
                   for t in (0.5, 0.8, 0.9, 0.95, 0.98)},
        "wrong_top1": pairs(known & ~correct),
        "wrong_named": pairs(yes & known & ~correct),
        "wrong_named_absent": pairs(yes & ~known),
    }


def load(folder: Path) -> tuple[list[dict], np.ndarray, dict | None, dict, dict | None]:
    """A PHOTOS_DIR's photos, vectors, text read, product names and vision model answers. Text and answers are
    None when it has none; names come from its own names.json if it has one, else from this package's."""
    photos = [json.loads(line) for line in (folder / "photos.jsonl").read_text().splitlines()]
    with np.load(folder / "vectors.npz", allow_pickle=False) as f:
        if f["files"].tolist() != [p["file"] for p in photos]:
            raise ValueError("vectors.npz doesn't match photos.jsonl: run embed.py again")
        v = f["v"]
    text, names, same = (json.loads(p.read_text()) if (p := folder / name).exists() else None
                         for name in ("text.json", "names.json", "same.json"))
    names = names or json.loads(NAMES.read_text())
    if text is not None and (lost := {p["sku_id"] for p in photos} - set(names)):
        raise ValueError(f"names.json has no brand and model for {', '.join(sorted(lost)[:5])}")
    return photos, v, text, names, same


def main(folder: Path) -> None:
    r = measure(*load(folder))
    (folder / "report.json").write_text(json.dumps(r, indent=1) + "\n")
    print(json.dumps(r, indent=1))
    print(f"gates: precision >= 0.95 and coverage >= 0.30 at tau {TAU}, margin {MIN_MARGIN}; ECE <= 0.03")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
