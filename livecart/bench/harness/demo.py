"""One web page that plays a recorded run: the video, a box on what the detector saw, and each
product popping up at the moment its event resolved, with a sample product page behind it.

    python -m livecart.bench.harness.demo RUN_DIR --video FILE.mp4 --catalog PHOTOS_DIR --out demo.html

RUN_DIR is what refpipe wrote for one stream. The page is a single file holding the video and the
photos, so keep it out of this repo. --first puts a catalog photo first on its product's page;
--credits is a photos.jsonl for the pictures seen in the video.

It is a replay, not a live run, and says so; its shop button is a placeholder.
"""
from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

from ..match.measure import load, split
from .refpipe.config import DEFAULT_CONFIG
from .refpipe.yoloe import YoloeDetector

TEMPLATE = Path(__file__).with_name("demo.html")


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _uri(path: Path, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


def _credit(p: dict) -> dict:
    return {k: p[k] for k in ("title", "author", "licence", "page")}


def collect(run: Path, catalog: Path, first: list[str] | tuple = ()) -> dict:
    """What the page shows: boxes per looked-at frame, and the products whose events resolved."""
    head, *events = _rows(run / "events.jsonl")
    if len(head["streams"]) != 1:
        raise ValueError(f"the demo shows one stream, this run has {len(head['streams'])}")
    photos, _, _, names, _ = load(catalog)
    shown = [p for p, k in zip(photos, split(photos), strict=True) if k]  # only what crops were compared with
    if lost := set(first) - {p["file"] for p in shown}:
        raise ValueError(f"not a catalog photo: {', '.join(sorted(lost))}")

    began: dict[str, int] = {}
    products: dict[str, dict] = {}
    for e in events:
        if e["kind"] != "product":
            continue
        began.setdefault(e["event_id"], e["media_ms"])
        if e["to"] == "RESOLVED" and e["sku"] not in products:
            mine = sorted((p for p in shown if p["sku_id"] == e["sku"]), key=lambda p: p["file"] not in first)
            products[e["sku"]] = {
                "sku": e["sku"], "maker": names[e["sku"]][0], "name": names[e["sku"]][1],
                "first_ms": began[e["event_id"]], "ms": e["media_ms"],
                "photos": [{"file": p["file"], **_credit(p)} for p in mine]}

    # shortcut: assumes the default confidence gate, save the run's config next to it if one ever changes it
    least = DEFAULT_CONFIG["qualify"]["min_confidence_milli"]
    frames: dict[int, list] = {f["media_ms"]: [] for f in _rows(run / "frames.jsonl")}
    for d in _rows(run / "detections.jsonl"):
        cutoffs = YoloeDetector.class_min_confidence if d["detector"] == "yoloe" else {}
        if d["score"] < 1000 * cutoffs.get(d["class"], least):
            continue
        p = products.get(d["sku_id"])
        named = d["sku_id"] if p and p["ms"] <= d["frame_ms"] else None
        b = d["box"]
        frames[d["frame_ms"]].append([b["x"], b["y"], b["w"], b["h"], d["class"], named])
    return {"frames": sorted(frames.items()), "products": list(products.values())}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--catalog", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--first", action="append", default=[], metavar="PHOTO")
    ap.add_argument("--credits", type=Path)
    a = ap.parse_args(argv)
    data = collect(a.run, a.catalog, a.first)
    for p in data["products"]:
        for photo in p["photos"]:
            photo["src"] = _uri(a.catalog / photo["file"], "image/jpeg")
    data["credits"] = [_credit(p) for p in _rows(a.credits)] if a.credits else []
    data["video"] = _uri(a.video, "video/mp4")
    text = json.dumps(data).replace("<", "\\u003c")  # so no photo's title or author can end the script
    a.out.write_text(TEMPLATE.read_text().replace("/*DATA*/null", text))
    print(f"{a.out}: {len(data['products'])} products, {a.out.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
