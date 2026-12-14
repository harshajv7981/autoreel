"""A small local page for attaching label-catalog SKUs to finished CVAT tracks.

    python -m livecart.bench.labels attach --labels DIR REC_DIR ... [--port 8765]

CVAT is good at boxes and poor at picking one of thousands of SKUs, so labelers draw
tracks there, import them (cvat.py), then open this page. It lists each appearance
(those without a SKU first) with a crop of its middle keyframe, and a dropdown of the
catalog SKUs of the same class. Choosing one, or typing a brand and model when the SKU
is unknown, rewrites products.jsonl and adds a line to attach_log.jsonl.

The page listens on 127.0.0.1 only, checks the Host header, and every form carries a
token made at start-up, so another web page can't post to it. Footage never leaves the
machine: crops are made with ffmpeg into a local cache.
"""
from __future__ import annotations

import asyncio
import html
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

from ..common import canonical, ff
from . import labelset
from .validate import recordings_info

THUMB_WIDTH = 240


def _rec_dirs_by_id(rec_dirs: list[Path]) -> dict[str, Path]:
    out = {}
    for d in rec_dirs:
        m = json.loads((Path(d) / "manifest.json").read_bytes())
        out[m["recording_id"]] = Path(d)
    return out


def _middle(p: dict) -> dict:
    return p["keyframes"][len(p["keyframes"]) // 2]


def crop(rec_dir: Path, media_ms: int, box: dict, out: Path) -> Path:
    """One JPEG of box at media_ms, from the packaged segment that holds it, or video.mp4."""
    seg_list = rec_dir / "video" / "segments.jsonl"
    if seg_list.exists():
        segs = canonical.read_jsonl(seg_list)
        seg = next((s for s in segs if s["start_ms"] <= media_ms < s["start_ms"] + s["duration_ms"]), segs[-1])
        src, offset = rec_dir / seg["file"], media_ms - seg["start_ms"]
    else:
        src, offset = rec_dir / "video.mp4", media_ms
    out.parent.mkdir(parents=True, exist_ok=True)
    vf = f"crop={box['w']}:{box['h']}:{box['x']}:{box['y']},scale={THUMB_WIDTH}:-2"
    ff.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-ss", f"{offset // 1000}.{offset % 1000:03d}",
            "-frames:v", "1", "-vf", vf, "-q:v", "4", out])
    return out


class AttachPage:
    def __init__(self, labels: Path, rec_dirs: list[Path], catalog: Path | None = None,
                 cache: Path | None = None, annotator: str = "unknown"):
        self.labels, self.catalog_path, self.annotator = Path(labels), catalog, annotator
        self.recs = _rec_dirs_by_id(rec_dirs)
        self.info = recordings_info(rec_dirs)
        self.cache = Path(cache) if cache else self.labels / ".thumbs"
        self.token = secrets.token_urlsafe(24)
        self.lock = asyncio.Lock()
        self.allowed_hosts: set[str] = set()

    def load(self) -> labelset.LabelSet:
        return labelset.load(self.labels, self.catalog_path)

    def app(self) -> web.Application:
        a = web.Application(middlewares=[self._host_check])
        a.router.add_get("/", self.index)
        a.router.add_get("/thumb/{label_id}.jpg", self.thumb)
        a.router.add_post("/attach", self.attach)
        return a

    @web.middleware
    async def _host_check(self, request: web.Request, handler):
        if self.allowed_hosts and request.host not in self.allowed_hosts:
            raise web.HTTPForbidden(text="wrong host")
        return await handler(request)

    async def index(self, request: web.Request) -> web.Response:
        ls = self.load()
        by_class: dict[str, list[dict]] = {}
        for c in ls.catalog:
            by_class.setdefault(c["class"], []).append(c)
        todo = sorted(ls.products, key=lambda p: (p["sku_id"] is not None, p["recording_id"], p["start_ms"]))
        e = html.escape
        rows = []
        for p in todo:
            opts = ['<option value="">(SKU not known: use brand and model)</option>']
            for c in sorted(by_class.get(p["class"], []), key=lambda c: (c["brand"], c["model"], c["sku_id"])):
                sel = " selected" if c["sku_id"] == p["sku_id"] else ""
                opts.append(f'<option value="{e(c["sku_id"])}"{sel}>{e(c["brand"])} {e(c["model"])} '
                            f'({e(c["sku_id"])})</option>')
            state = "SKU attached" if p["sku_id"] else "no SKU"
            rows.append(
                f'<tr id="{e(p["label_id"])}"><td><img src="thumb/{e(p["label_id"])}.jpg" width="{THUMB_WIDTH}" '
                f'alt=""></td><td>{e(p["label_id"])}<br>{e(p["class"])}, {p["start_ms"]} to {p["end_ms"]} ms'
                f'<br>{state}</td><td><form method="post" action="attach">'
                f'<input type="hidden" name="token" value="{e(self.token)}">'
                f'<input type="hidden" name="label_id" value="{e(p["label_id"])}">'
                f'<select name="sku_id">{"".join(opts)}</select><br>'
                f'<input name="brand" placeholder="brand" value="{e(p["brand"] or "")}"> '
                f'<input name="model" placeholder="model" value="{e(p["model"] or "")}"> '
                f'<button>Save</button></form></td></tr>')
        missing = sum(1 for p in ls.products if p["sku_id"] is None)
        body = (f"<!doctype html><meta charset=utf-8><title>Attach SKUs</title>"
                f"<h1>Attach SKUs</h1><p>{len(ls.products)} appearances, {missing} without a SKU.</p>"
                f"<table>{''.join(rows)}</table>")
        return web.Response(text=body, content_type="text/html")

    async def thumb(self, request: web.Request) -> web.StreamResponse:
        lid = request.match_info["label_id"]
        p = next((p for p in self.load().products if p["label_id"] == lid), None)
        if p is None or p["recording_id"] not in self.recs:
            raise web.HTTPNotFound()
        kf = _middle(p)
        out = self.cache / f"{lid}_{kf['media_ms']}.jpg"
        if not out.exists():
            try:
                await asyncio.to_thread(crop, self.recs[p["recording_id"]], kf["media_ms"], kf["box"], out)
            except ff.FFmpegError:
                raise web.HTTPNotFound() from None
        return web.FileResponse(out)

    def apply(self, label_id: str, sku_id: str | None, brand: str | None, model: str | None) -> dict:
        """Attach a SKU (or brand and model) to one appearance and log it. Returns the new record."""
        ls = self.load()
        if ls.problems:
            raise ValueError(f"the label files have problems; run validate first ({ls.problems[0]})")
        p = next((p for p in ls.products if p["label_id"] == label_id), None)
        if p is None:
            raise ValueError(f"no appearance {label_id}")
        before = {k: p[k] for k in ("sku_id", "brand", "model")}
        if sku_id:
            c = next((c for c in ls.catalog if c["sku_id"] == sku_id), None)
            if c is None:
                raise ValueError(f"{sku_id} is not in the catalog")
            if c["class"] != p["class"]:
                raise ValueError(f"{sku_id} is a {c['class']}, not a {p['class']}")
            p.update(sku_id=sku_id, brand=c["brand"], model=c["model"])
        else:
            if not brand:
                raise ValueError("give a SKU, or a brand when the SKU isn't known")
            p.update(sku_id=None, brand=brand[:200], model=(model or None) and model[:200])
        labelset.write_products(self.labels, ls.products)
        entry = {"label_id": label_id, "before": before, "after": {k: p[k] for k in ("sku_id", "brand", "model")},
                 "by": self.annotator, "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with open(self.labels / "attach_log.jsonl", "ab") as f:
            f.write(canonical.dumps_line(entry))
        return p

    async def attach(self, request: web.Request) -> web.Response:
        form = await request.post()
        if not secrets.compare_digest(str(form.get("token", "")), self.token):
            raise web.HTTPForbidden(text="bad token; reload the page")
        lid = str(form.get("label_id", ""))
        async with self.lock:
            try:
                self.apply(lid, str(form.get("sku_id", "")).strip() or None,
                           str(form.get("brand", "")).strip() or None, str(form.get("model", "")).strip() or None)
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc)) from None
        raise web.HTTPSeeOther(f"./#{lid}")


def serve(page: AttachPage, port: int) -> None:
    page.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    print(f"Open http://127.0.0.1:{port}/ (only this machine can reach it).")
    web.run_app(page.app(), host="127.0.0.1", port=port, print=None)
