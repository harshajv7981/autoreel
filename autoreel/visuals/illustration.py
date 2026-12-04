"""Optional illustrated backdrops from Google's Gemini image model ("Nano Banana").

Off by default. Turn on with visuals.provider: illustration and the GEMINI_API_KEY
environment variable. Stylized prompts only, unless the channel is set to realistic.
Every Gemini image carries a SynthID watermark, so YouTube can detect it: stylized
backdrops get at most a label in the description; realistic ones are declared on upload.
"""
import base64
import hashlib
import io
import json
import os
import re
import urllib.request
from pathlib import Path

from PIL import Image

from .. import log

API = "https://generativelanguage.googleapis.com/v1/models/{model}:generateContent"
STYLES = ["flat vector illustration with paper-cut layers", "bold screen-print poster illustration",
          "minimal geometric illustration", "ink and wash illustration", "retro travel-poster illustration"]
# Distress bait is demonetized as "off-putting" content; never ask for it.
DISTRESS = re.compile(r"\b(blood|gore|injur\w*|wound\w*|dying|dead|corpse|crying|abus\w*|starv\w*|drown\w*|"
                      r"trapped|suffering|torture\w*|crash victims?|accident victims?)\b", re.I)
NAME = re.compile(r"(?<!^)(?<![.!?] )\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")


def build_prompt(scene: str, palette: list[str], facts: str, realism: str, vertical: bool, style_seed: int) -> tuple[str, str] | None:
    """-> (prompt, ai_media) or None when the scene can't be drawn safely."""
    scene = scene.strip()
    if not scene or DISTRESS.search(scene):
        return None
    shape = "tall vertical 9:16 composition" if vertical else "wide 16:9 composition"
    names = NAME.findall(scene)       # "Babe Ruth", "Don Bradman": real people are never drawn photoreal
    if realism == "realistic" and not names:
        style, ai = "photorealistic, natural light, documentary look", "realistic"
    else:                      # anything naming someone is only ever drawn stylized
        style, ai = STYLES[style_seed % len(STYLES)], "stylized"
    prompt = (f"{scene}. {style}, limited palette of {', '.join(palette)}, {shape}, "
              "no text, no letters, no logos, no watermarks, no recognisable real people, nothing distressing.")
    return prompt, ai


def generate(prompt: str, model: str, cache_dir: Path, timeout: int = 90) -> Image.Image | None:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        log.warning("visuals.provider is 'illustration' but GEMINI_API_KEY is not set; using motion scenes only")
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{hashlib.sha1((model + prompt).encode()).hexdigest()[:16]}.png"
    if cached.exists():
        return Image.open(cached).convert("RGB")
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseModalities": ["IMAGE"]}}
    req = urllib.request.Request(API.format(model=model), data=json.dumps(body).encode(),
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        log.warning("Gemini image request failed: %s", e)
        return None
    for cand in data.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                img = Image.open(io.BytesIO(base64.b64decode(inline["data"]))).convert("RGB")
                img.save(cached)
                return img
    log.warning("Gemini returned no image for the backdrop")
    return None


def backdrop(settings: dict, scene: str, facts: str, palette: list[str], vertical: bool, cache_dir: Path,
             style_seed: int) -> tuple[Image.Image, str, str] | None:
    """-> (image, ai_media, prompt) or None."""
    built = build_prompt(scene, palette, facts, settings.get("realism", "stylized"), vertical, style_seed)
    if not built:
        return None
    prompt, ai = built
    img = generate(prompt, settings.get("gemini_image_model", "gemini-3.1-flash-image"), cache_dir)
    return (img, ai, prompt) if img is not None else None
