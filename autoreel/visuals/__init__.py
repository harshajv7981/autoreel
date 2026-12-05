"""AI visuals around real footage and real numbers ("mixed" mode).

What's AI-made: short animated scenes (title openers, the reveal before #1 in a ranking,
long-form chapter cards). Claude designs each scene; it's drawn in code as flat shapes and
type, optionally over an illustrated backdrop from Gemini. The footage and the stats stay real.

How it's declared on YouTube:
- stylized scenes (the default) are not realistic, so no disclosure is needed and uploads
  say containsSyntheticMedia = false;
- realistic backdrops (visuals.realism: realistic) are declared: containsSyntheticMedia = true,
  and YouTube shows its AI label. YouTube says the label doesn't affect reach or monetization.
"""
import json
import random
from dataclasses import dataclass, field
from pathlib import Path

from .. import log
from ..ff import run
from . import illustration, motion

NONE, STYLIZED, REALISTIC = "none", "stylized", "realistic"
RANK = {NONE: 0, STYLIZED: 1, REALISTIC: 2}
DEFAULTS = {"enabled": False, "provider": "motion", "realism": "stylized", "gemini_image_model": "gemini-3.1-flash-image",
            "shorts_share": 0.5, "stats_share": 0.4, "ranking_intro": True, "ranking_reveal": True,
            "longform_cards": True, "intro_seconds": [1.2, 1.8], "reveal_seconds": 0.8, "describe": True}


def settings(cfg, ch=None) -> dict:
    s = dict(DEFAULTS)
    s.update(cfg.get("visuals") or {})
    if ch is not None:
        s.update(ch.get("visuals") or {})
    return s


def strongest(*kinds: str) -> str:
    return max((k or NONE for k in kinds), key=lambda k: RANK.get(k, 0))


def declares_synthetic(meta: dict) -> bool:
    """The upload flag. True only for realistic AI imagery, exactly as YouTube's rule asks."""
    return meta.get("ai_media") == REALISTIC


def note(ai_media: str) -> str | None:
    if ai_media == STYLIZED:
        return "Animated title scenes are made with AI tools. All footage and numbers are real."
    if ai_media == REALISTIC:
        return "Some backdrop images are AI-generated. All footage and numbers are real."
    return None


def add_note(description: str, ai_media: str, enabled: bool = True) -> str:
    line = note(ai_media) if enabled else None
    return f"{description}\n\n{line}" if line else description


def shorts_enc(cfg) -> list[str]:
    """Same encoder settings as render_base, so scenes and clips join cleanly."""
    return ["-c:v", "libx264", "-preset", cfg.compose.preset, "-crf", str(cfg.compose.crf), "-pix_fmt", "yuv420p",
            "-r", "30", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]


@dataclass
class Scene:
    path: Path
    seconds: float
    ai_media: str
    look: dict = field(default_factory=dict)


class Scenes:
    def __init__(self, cfg, llm, db=None):
        self.cfg, self.llm, self.db = cfg, llm, db

    def active(self, ch=None) -> bool:
        return bool(settings(self.cfg, ch).get("enabled"))

    def roll(self, ch, share_key: str, seed: int) -> bool:
        s = settings(self.cfg, ch)
        return s.get("enabled") and random.Random(seed * 31 + 7).random() < float(s.get(share_key, 0))

    def intro_seconds(self, ch, seed: int) -> float:
        lo, hi = settings(self.cfg, ch).get("intro_seconds", [1.2, 1.8])
        return round(random.Random(seed).uniform(lo, hi), 2)

    def recent_looks(self, ch) -> list[str]:
        if self.db is None:
            return []
        rows = self.db.c.execute("SELECT meta FROM clips WHERE channel=? ORDER BY id DESC LIMIT 20", (ch.name,))
        looks = []
        for r in rows:
            for sc in (json.loads(r[0] or "{}").get("scenes") or []):
                if sc.get("background"):
                    looks.append(sc["background"])
        return looks

    def make(self, ch, kind: str, lines: list[str], facts: str, seed: int, out: Path, seconds: float,
             size: tuple[int, int] = (1080, 1920), enc: list[str] | None = None) -> Scene | None:
        s = settings(self.cfg, ch)
        if not s.get("enabled"):
            return None
        vertical = size[1] > size[0]
        recent = self.recent_looks(ch)
        try:
            spec = motion.design(self.llm, kind, [ln for ln in lines if ln], facts, seconds, seed, recent, vertical)
            ai, image, prompt = STYLIZED, None, ""
            if s.get("provider") == "illustration" and spec.get("illustration"):
                got = illustration.backdrop(s, spec["illustration"], facts, spec["palette"], vertical,
                                            self.cfg.paths.data / "ai_backdrops", seed)
                if got:
                    image, ai, prompt = got
            motion.render(spec, out, seconds, size, enc or shorts_enc(self.cfg), image, seed)
        except Exception as e:  # noqa: BLE001  a scene is optional: never lose the video over it
            log.warning("scene %s skipped: %s", kind, e)
            out.unlink(missing_ok=True)
            return None
        look = {"kind": kind, "background": spec["background"], "palette": spec["palette"][2],
                "designer": spec.get("designer"), "backdrop": bool(image is not None), "ai_media": ai,
                "texts": [t["text"] for t in spec["texts"]]}
        if prompt:
            look["backdrop_prompt"] = prompt
        log.info("scene %s: %s/%s, %.1fs (%s)", kind, spec["background"], spec["camera"], seconds, ai)
        return Scene(out, seconds, ai, look)


def prepend(scene: Path, video: Path, out: Path, cfg, mute_scene: bool = False) -> Path:
    """scene + video -> out, re-encoded once with the Shorts settings, metadata stripped.
    mute_scene silences the scene's sound effect, so a muted clip stays muted."""
    run(["ffmpeg", "-y", "-i", str(scene.resolve()), "-i", str(video.resolve()), "-filter_complex",
         "[0:v]setsar=1,fps=30,format=yuv420p[v0];[1:v]setsar=1,fps=30,format=yuv420p[v1];"
         f"[0:a]{'volume=0,' if mute_scene else ''}aformat=sample_rates=48000:channel_layouts=stereo[a0];"
         "[1:a]aformat=sample_rates=48000:channel_layouts=stereo[a1];"
         "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]",
         "-map", "[v]", "-map", "[a]", *shorts_enc(cfg), "-map_metadata", "-1", "-map_chapters", "-1",
         "-fflags", "+bitexact", "-movflags", "+faststart", str(out.resolve())])
    return out
