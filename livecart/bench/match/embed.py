"""Turn product photos into the two sets of vectors the matcher compares.

    python -m livecart.bench.match.embed PHOTOS_DIR

Needs livecart/requirements-match.txt. The models are fetched from Hugging Face on first
use, at fixed revisions and as safetensors, which hold weights only and run no code.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

# Smaller than the blueprint's picks (SigLIP2-so400m, DINOv3-ViT-L) so they run on a laptop.
# DINOv3 also needs its licence accepted on Hugging Face; DINOv2 is Apache-2.0, like SigLIP2.
SIGLIP = ("google/siglip2-base-patch16-384", "f775b65a79762255128c981547af89addcfe0f88")
DINO = ("facebook/dinov2-base", "f9e44c814b77203eaa57a6bdbbd535f21ede1415")
BATCH = 8


def embed(files: list[Path], which: tuple[str, str]) -> np.ndarray:
    import torch
    from PIL import Image, ImageOps
    from transformers import AutoImageProcessor, AutoModel

    name, revision = which
    device = "mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu"
    kw = {"revision": revision, "trust_remote_code": False}
    processor = AutoImageProcessor.from_pretrained(name, **kw)
    model = AutoModel.from_pretrained(name, use_safetensors=True, **kw).to(device).eval()
    if hasattr(model, "vision_model"):
        model = model.vision_model  # SigLIP2's text half isn't needed
    rows = []
    for i in range(0, len(files), BATCH):
        images = []
        for file in files[i:i + BATCH]:
            im = ImageOps.exif_transpose(Image.open(file)).convert("RGB")
            # Pad to a square, so neither model crops the ends off a long product.
            images.append(ImageOps.pad(im, (max(im.size),) * 2, color=(255, 255, 255)))
        with torch.inference_mode():
            v = model(**processor(images=images, return_tensors="pt").to(device)).pooler_output
        rows.append(torch.nn.functional.normalize(v.float(), dim=-1).cpu().numpy())
    return np.concatenate(rows)


def main(folder: Path) -> None:
    files = [json.loads(line)["file"] for line in (folder / "photos.jsonl").read_text().splitlines()]
    paths = [folder / f for f in files]
    np.savez(folder / "vectors.npz", files=np.array(files), s=embed(paths, SIGLIP), d=embed(paths, DINO))
    print(len(files), "photos embedded")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
