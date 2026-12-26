"""Turn product photos into the vectors the matcher compares.

    python -m livecart.bench.match.embed PHOTOS_DIR

Needs livecart/requirements-match.txt. The model is fetched from Hugging Face on first
use, at a fixed revision and as safetensors, which hold weights only and run no code.
"""
from __future__ import annotations

import json
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np

# Smaller than the blueprint's pick (SigLIP2-so400m), so it runs on a laptop.
SIGLIP = ("google/siglip2-base-patch16-384", "f775b65a79762255128c981547af89addcfe0f88")
BATCH = 8


@lru_cache(maxsize=1)  # crops come one at a time
def _model(which: tuple[str, str]):
    import torch
    from transformers import AutoImageProcessor, AutoModel

    name, revision = which
    device = "mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu"
    kw = {"revision": revision, "trust_remote_code": False}
    processor = AutoImageProcessor.from_pretrained(name, **kw)
    model = AutoModel.from_pretrained(name, use_safetensors=True, **kw).to(device).eval()
    if hasattr(model, "vision_model"):
        model = model.vision_model  # SigLIP2's text half isn't needed
    return processor, model, device


def embed(files: list[Path], which: tuple[str, str]) -> np.ndarray:
    import torch
    from PIL import Image, ImageOps

    processor, model, device = _model(which)
    rows = []
    for i in range(0, len(files), BATCH):
        images = []
        for file in files[i:i + BATCH]:
            im = ImageOps.exif_transpose(Image.open(file)).convert("RGB")
            # Pad to a square, so the model never crops the ends off a long product.
            images.append(ImageOps.pad(im, (max(im.size),) * 2, color=(255, 255, 255)))
        with torch.inference_mode():
            v = model(**processor(images=images, return_tensors="pt").to(device)).pooler_output
        rows.append(torch.nn.functional.normalize(v.float(), dim=-1).cpu().numpy())
    return np.concatenate(rows)


def main(folder: Path) -> None:
    files = [json.loads(line)["file"] for line in (folder / "photos.jsonl").read_text().splitlines()]
    paths = [folder / f for f in files]
    np.savez(folder / "vectors.npz", files=np.array(files), v=embed(paths, SIGLIP))
    print(len(files), "photos embedded")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
