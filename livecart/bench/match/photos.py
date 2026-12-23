"""Collect free-licensed photos of known products from Wikimedia Commons, for measuring matching.

    python -m livecart.bench.match.photos OUT_DIR

photos.json lists them, picked by eye before any matching was run: one whole product filling
much of the photo, out of its box, and no photo uploaded twice. They go to OUT_DIR, never into
this public repo; photos.jsonl keeps each one's uploader, licence and page. Products are
models, not colourways, and a few (Razer Naga, AirPods) cover several generations.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://commons.wikimedia.org/w/api.php?"
WIDTH = 960
PHOTOS = Path(__file__).with_name("photos.json")  # class -> product -> Commons file names


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "livecart-match-bench/0.1"})
    for wait in (10, 30, 60, None):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or wait is None:
                raise
            time.sleep(max(wait, int(e.headers.get("Retry-After") or 0)))
    raise AssertionError("unreachable")


def listing(titles: list[str]) -> list[dict]:
    q = {"action": "query", "format": "json", "titles": "|".join(f"File:{t}" for t in titles), "prop": "imageinfo",
         "iiprop": "url|user|extmetadata", "iiurlwidth": str(WIDTH), "iiextmetadatafilter": "LicenseShortName"}
    pages, more = {}, {}
    while more is not None:  # a long list comes in several replies, each filling in more of the photos
        reply = json.loads(get(API + urllib.parse.urlencode({**q, **more})))
        for p in reply["query"]["pages"].values():
            pages.setdefault(p["title"], {}).update(p)
        more = reply.get("continue")
    out = []
    for t in titles:
        if "imageinfo" not in (p := pages.get(f"File:{t}", {})):
            raise SystemExit(f"Commons no longer has {t}: take it out of photos.json")
        info = p["imageinfo"][0]
        out.append({"author": info["user"], "title": t, "page": info["descriptionurl"],
                    "licence": info["extmetadata"].get("LicenseShortName", {}).get("value", "see page"),
                    "url": info["thumburl"]})
    return out


def main(out: Path) -> None:
    if Path(__file__).resolve().parents[3] in out.resolve().parents:
        raise SystemExit("choose a folder outside this repo: it is public")
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for cls, products in json.loads(PHOTOS.read_text()).items():
        for sku, titles in products.items():
            for n, photo in enumerate(listing(titles)):
                file = f"{sku}_{n:02d}.jpg"
                if not (out / file).exists():
                    (out / file).write_bytes(get(photo["url"]))
                    time.sleep(0.5)
                rows.append({"file": file, "sku_id": sku, "class": cls, **photo})
            print(sku, len(titles), flush=True)
            time.sleep(1)
    (out / "photos.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
