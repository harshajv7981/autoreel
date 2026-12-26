"""Name the product in a crop from a video frame, for a detector that only knows its class (blueprint 3.5, 3.6).

The catalog is a PHOTOS_DIR as measure.py uses it. Its photos of each product are what a crop
is compared with, and its questions teach the odds, so a crop is judged by exactly the signals
the folder was measured with: text is read only if it has text.json (needs a Mac with Xcode's
swiftc), and the vision model is asked only if it has same.json (needs Ollama).

shortcut: every qualified crop of a track without a name is looked at, one at a time, and the check
alone takes seconds; keep the blueprint's best 3 crops per track before running on a live stream.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

import numpy as np

from .embed import SIGLIP, embed
from .matcher import Calibrator, Catalog, resolve
from .measure import _h, ask, load
from .verify import compare

# How often a product on screen isn't in the catalog. A guess: lower names more, and more of them wrongly
# (docs/livecart-p2-matching.md); set it from real streams once some are labelled.
MISSING = 0.1


def save(crop: np.ndarray, path: Path) -> None:
    from PIL import Image

    Image.fromarray(crop).save(path, quality=95)


def build_reader(out: Path) -> Callable[[Path], list[str]]:
    """Compile ocr.swift, since starting it as a script takes longer than reading a crop."""
    if shutil.which("swiftc") is None:
        raise RuntimeError("this catalog was measured with text, which needs a Mac with swiftc; "
                           "to match without text, use a copy without text.json and measure it again")
    subprocess.run(["swiftc", "-O", str(Path(__file__).with_name("ocr.swift")), "-o", str(out / "ocr")], check=True)

    def read(file: Path) -> list[str]:
        subprocess.run([str(out / "ocr"), str(file.parent)], check=True, stdout=subprocess.DEVNULL)
        return json.loads((file.parent / "text.json").read_text())[file.name]
    return read


class CropMatcher:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        photos, v, text, names, same = load(self.folder)
        in_cat, rows, _ = ask(photos, v, text, names, same=same)
        # measure.py asks every question with and without its product; keep enough of the second kind for MISSING
        keep = 1000 * MISSING / (1 - MISSING)
        rows = [r for r in rows if r[1] or _h("miss|" + photos[r[0]]["file"]) % 1000 < keep]
        sku = np.array([p["sku_id"] for p in photos])
        self.cal = Calibrator([r[2].features for r in rows], [r[2].sku == sku[r[0]] for r in rows])
        self.cat = Catalog(sku[in_cat], np.array([p["class"] for p in photos])[in_cat], v[in_cat], names)
        self.files = [p["file"] for p, kept in zip(photos, in_cat, strict=True) if kept]
        self.checks = same is not None
        self.tmp = tempfile.TemporaryDirectory(prefix="livecart-crops-")
        self.read = build_reader(Path(self.tmp.name)) if text is not None else None
        self.lock = threading.Lock()  # streams run in threads and share the models and the one crop file
        used = [self.folder / n for n in ("photos.jsonl", "vectors.npz", "names.json", "text.json", "same.json")]
        lines = [f"{f.name} {hashlib.sha256(f.read_bytes()).hexdigest()}\n" for f in used if f.exists()]
        self.sha256 = hashlib.sha256("".join(lines).encode()).hexdigest()

    def name(self, cls: str, crop: np.ndarray) -> str | None:
        """The product in an RGB crop of this class, or None when it isn't sure enough."""
        if cls not in self.cat.classes:
            return None
        with self.lock:
            file = Path(self.tmp.name) / "crop.jpg"
            save(crop, file)
            check = (lambda k: compare(file, self.folder / self.files[k])) if self.checks else None
            return resolve(self.cat, self.cal, cls, embed([file], SIGLIP)[0],
                           text=self.read(file) if self.read else (), check=check)
