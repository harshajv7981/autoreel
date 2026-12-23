"""Ask a vision model whether a photo and its best catalog match are the same product (blueprint 3.5, step 5).

    ollama serve
    python -m livecart.bench.match.verify PHOTOS_DIR

Compares every pair measure.py needs and saves same.json: "photo|catalog photo" -> chance
they are the same product. Run it again to carry on after a stop. Uses Qwen 3.5 9B through
Ollama on this machine (about 6 GB of memory), standing in for the blueprint's Qwen2.5-VL-7B.
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import sys
import urllib.request
from pathlib import Path

import numpy as np

from .measure import NAMES, ask

MODEL = "qwen3.5:9b"
SIDE = 384  # pixels; at 960 it took ten times as long
RULE = "You compare two product photos. Reply with one letter only: Y or N."
QUESTION = "Do both photos show the same product model? The colour, angle and background may differ. Y or N?"


def chance(top: list[dict]) -> float:
    """P(yes) from the likeliest first tokens: the share of yes in yes plus no."""
    yes, no = (sum(math.exp(t["logprob"]) for t in top if t["token"].strip().upper() == k) for k in "YN")
    if yes + no < 0.5:
        raise ValueError(f"the model didn't answer Y or N: {top[:3]}")
    return yes / (yes + no)


def picture(file: Path) -> str:
    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(file)).convert("RGB")
    im.thumbnail((SIDE, SIDE))
    out = io.BytesIO()
    im.save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def compare(a: Path, b: Path) -> float:
    body = {"model": MODEL, "stream": False, "think": False, "logprobs": True, "top_logprobs": 20,
            "options": {"temperature": 0, "num_predict": 1, "num_ctx": 2048},
            "messages": [{"role": "system", "content": RULE},
                         {"role": "user", "content": QUESTION, "images": [picture(a), picture(b)]}]}
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
    req = urllib.request.Request(f"http://{host}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return chance(json.load(r)["logprobs"][0]["top_logprobs"])


def main(folder: Path) -> None:
    photos = [json.loads(line) for line in (folder / "photos.jsonl").read_text().splitlines()]
    text, out = folder / "text.json", folder / "same.json"
    lines = json.loads(text.read_text()) if text.exists() else None
    with np.load(folder / "vectors.npz", allow_pickle=False) as f:
        _, rows, _ = ask(photos, f["s"], f["d"], lines, json.loads(NAMES.read_text()))
    same = json.loads(out.read_text()) if out.exists() else {}
    todo = sorted({r[3] for r in rows} - set(same))
    for n, pair in enumerate(todo, 1):
        a, b = pair.split("|")
        same[pair] = round(compare(folder / a, folder / b), 4)
        out.write_text(json.dumps(same, indent=1, sort_keys=True) + "\n")
        if n % 20 == 0 or n == len(todo):
            print(n, "of", len(todo), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
