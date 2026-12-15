"""Convert CVAT box tracks to product labels, and product labels back to CVAT.

Labelers draw boxes in CVAT (self-hosted, footage never leaves our machines) and export
"CVAT for video 1.1" XML. Each <track> is one item; its label is the product class.
Attributes on its boxes (mutable or not, CVAT writes them on every box):

    sku         a label-catalog sku_id, or empty when the SKU isn't known yet
    brand       brand when the SKU is unknown (else taken from the catalog)
    model       model when the SKU is unknown
    shot_type   close | medium | wide
    truncated   true when the item runs off the frame (default: the box touches an edge)
    blurred     true when motion blur hides the item

Box rows carry occluded="1" and outside="1" themselves. A track that goes outside and
comes back becomes two appearances. CVAT exports a box for every frame; the converter
keeps the labeler's keyframes, the first and last visible box, and enough exported
boxes that no two kept boxes are more than a second apart, so the validator's
once-a-second rule holds and nothing is lost (CVAT's in-between boxes are linear, like
ours). Frames turn into media time with the recording's frame rate.

    python -m livecart.bench.labels cvat import EXPORT.xml REC_DIR --labels DIR --annotator NAME
    python -m livecart.bench.labels cvat export REC_DIR --labels DIR --out prelabels.xml
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from ..common import schemas

MAX_GAP_MS = 1000
TRUE = {"1", "true", "yes"}
SHOT_TYPES = ("close", "medium", "wide")


class CvatError(ValueError):
    pass


def frame_ms(frame: int, fps: dict) -> int:
    """Media time of a frame, rounded half up, in integer arithmetic."""
    num, den = 1000 * fps["den"] * frame, fps["num"]
    return (2 * num + den) // (2 * den)


def ms_frame(media_ms: int, fps: dict) -> int:
    num, den = media_ms * fps["num"], 1000 * fps["den"]
    return (2 * num + den) // (2 * den)


def _box(el: ET.Element, width: int, height: int) -> tuple[dict, bool]:
    """(box in whole pixels clamped to the frame, touches an edge)."""
    try:
        xtl, ytl, xbr, ybr = (float(el.get(k)) for k in ("xtl", "ytl", "xbr", "ybr"))
    except (TypeError, ValueError) as exc:
        raise CvatError(f"box at frame {el.get('frame')} has bad coordinates") from exc
    x0 = min(max(round(xtl), 0), width - 1)
    y0 = min(max(round(ytl), 0), height - 1)
    x1 = min(max(round(xbr), x0 + 1), width)
    y1 = min(max(round(ybr), y0 + 1), height)
    edge = x0 == 0 or y0 == 0 or x1 == width or y1 == height
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}, edge


def _attrs(el: ET.Element) -> dict[str, str]:
    return {a.get("name", ""): (a.text or "").strip() for a in el.findall("attribute")}


def _keep(rows: list[dict]) -> list[dict]:
    """Labeler keyframes, first and last, and fill-ins so no gap passes MAX_GAP_MS."""
    keep = [r for i, r in enumerate(rows) if r["keyframe"] or i in (0, len(rows) - 1)]
    out = [keep[0]]
    pos = 0
    for target in keep[1:]:
        while target["ms"] - out[-1]["ms"] > MAX_GAP_MS:
            # the last exported box no more than a second after the last kept one
            nxt = max((r for r in rows[pos:] if out[-1]["ms"] < r["ms"] <= out[-1]["ms"] + MAX_GAP_MS),
                      key=lambda r: r["ms"], default=None)
            if nxt is None:
                break
            out.append(nxt)
        out.append(target)
        pos = rows.index(target)
    return out


def _appearance(track_id: int, n: int, label: str, rows: list[dict], manifest: dict, annotator: str,
                catalog: dict[str, dict]) -> dict:
    first = rows[0]["attrs"]
    sku = first.get("sku") or None
    brand, model = first.get("brand") or None, first.get("model") or None
    if sku and sku in catalog:
        brand, model = catalog[sku]["brand"], catalog[sku]["model"]
    kept = _keep(rows)
    rec = {
        "schema_version": 1,
        "label_id": f"{manifest['recording_id']}_cvat_t{track_id:04d}_{n}",
        "recording_id": manifest["recording_id"],
        "class": label,
        "sku_id": sku, "brand": brand, "model": model,
        "start_ms": kept[0]["ms"], "end_ms": kept[-1]["ms"],
        "shot_type": first.get("shot_type") or "",
        "keyframes": [{"media_ms": r["ms"], "box": r["box"], "occluded": r["occluded"],
                       "truncated": r["truncated"], "blurred": r["blurred"]} for r in kept],
        "annotator": annotator,
        "double_labeled": False,
    }
    errs = schemas.errors("product_label", rec)
    if errs:
        raise CvatError(f"track {track_id} appearance {n}: {errs[0]}")
    return rec


def from_cvat(xml_bytes: bytes, manifest: dict, annotator: str, catalog: list[dict] | None = None,
              start_frame: int = 0) -> list[dict]:
    """Product labels from a CVAT for video 1.1 export of one recording."""
    if not re.fullmatch(r"[a-z0-9_]{1,64}", annotator):
        raise CvatError("annotator must be 1 to 64 of a-z, 0-9 and _")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise CvatError(f"not XML: {exc}") from exc
    if root.tag != "annotations":
        raise CvatError("not a CVAT export (root is not <annotations>)")
    if root.find("image") is not None:
        raise CvatError("this is a CVAT for images export; export as CVAT for video 1.1")
    by_sku = {c["sku_id"]: c for c in catalog or []}
    w, h, fps = manifest["width"], manifest["height"], manifest["fps"]
    out = []
    for track in root.findall("track"):
        tid, label = int(track.get("id", "0")), track.get("label", "")
        boxes = sorted(track.findall("box"), key=lambda b: int(b.get("frame", "0")))
        if not boxes:
            continue
        spans: list[list[dict]] = [[]]
        for b in boxes:
            if b.get("outside", "0") in TRUE:
                if spans[-1]:
                    spans.append([])
                continue
            box, edge = _box(b, w, h)
            attrs = _attrs(b)
            spans[-1].append({
                "ms": frame_ms(int(b.get("frame")) + start_frame, fps), "box": box, "attrs": attrs,
                "keyframe": b.get("keyframe", "1") in TRUE,
                "occluded": b.get("occluded", "0") in TRUE,
                "truncated": attrs["truncated"].lower() in TRUE if "truncated" in attrs else edge,
                "blurred": attrs.get("blurred", "").lower() in TRUE,
            })
        for n, rows in enumerate((s for s in spans if s), start=1):
            out.append(_appearance(tid, n, label, rows, manifest, annotator, by_sku))
    return sorted(out, key=lambda r: r["label_id"])


def to_cvat(products: list[dict], manifest: dict) -> bytes:
    """A CVAT for video 1.1 file with one track per appearance (pre-labels, or a round trip)."""
    fps, w, h = manifest["fps"], manifest["width"], manifest["height"]
    root = ET.Element("annotations")
    ET.SubElement(root, "version").text = "1.1"
    meta = ET.SubElement(ET.SubElement(root, "meta"), "task")
    ET.SubElement(meta, "size").text = str(manifest["frame_count"])
    size = ET.SubElement(meta, "original_size")
    ET.SubElement(size, "width").text = str(w)
    ET.SubElement(size, "height").text = str(h)
    last = manifest["frame_count"] - 1
    mine = sorted((p for p in products if p["recording_id"] == manifest["recording_id"]),
                  key=lambda p: (p["start_ms"], p["label_id"]))
    for tid, p in enumerate(mine):
        track = ET.SubElement(root, "track", id=str(tid), label=p["class"], source="manual")
        attrs = {"sku": p["sku_id"] or "", "brand": p["brand"] or "", "model": p["model"] or "",
                 "shot_type": p["shot_type"]}
        frames = []
        for k in p["keyframes"]:
            f, b = ms_frame(k["media_ms"], fps), k["box"]
            frames.append(f)
            el = ET.SubElement(track, "box", frame=str(f), outside="0", occluded="1" if k["occluded"] else "0",
                               keyframe="1", xtl=f"{b['x']}.00", ytl=f"{b['y']}.00", xbr=f"{b['x'] + b['w']}.00",
                               ybr=f"{b['y'] + b['h']}.00", z_order="0")
            for name, value in {**attrs, "truncated": str(k["truncated"]).lower(),
                                "blurred": str(k["blurred"]).lower()}.items():
                ET.SubElement(el, "attribute", name=name).text = value
        if frames[-1] < last:
            b = p["keyframes"][-1]["box"]
            ET.SubElement(track, "box", frame=str(frames[-1] + 1), outside="1", occluded="0", keyframe="1",
                          xtl=f"{b['x']}.00", ytl=f"{b['y']}.00", xbr=f"{b['x'] + b['w']}.00",
                          ybr=f"{b['y'] + b['h']}.00", z_order="0")
    ET.indent(root)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"


def read_manifest(rec_dir: Path) -> dict:
    return json.loads((Path(rec_dir) / "manifest.json").read_bytes())


def merge(existing: list[dict], new: list[dict], recording_id: str) -> list[dict]:
    """Replace one recording's CVAT-imported labels with a new import; keep everything else."""
    prefix = f"{recording_id}_cvat_"
    return [p for p in existing if not p["label_id"].startswith(prefix)] + new
