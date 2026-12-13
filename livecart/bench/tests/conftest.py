import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livecart.bench.replay.synth.generate import generate  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SYNTH_SECONDS = 40

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are needed for the synthetic stream tests",
)


@pytest.fixture(scope="session", params=["sports", "gear"])
def synth_pair(request, tmp_path_factory):
    """The same synthetic recording generated twice, into two folders."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is needed for the synthetic stream tests")
    base = tmp_path_factory.mktemp(f"synth_{request.param}")
    a = generate(base / "a", request.param, seed=7, duration_s=SYNTH_SECONDS)
    b = generate(base / "b", request.param, seed=7, duration_s=SYNTH_SECONDS)
    return request.param, a, b


def _packaged(tmp_path_factory, profile: str, seed: int) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is needed for the packaged-recording tests")
    from livecart.bench.replay.package.packager import package

    base = tmp_path_factory.mktemp(f"{profile}_recording")
    src = generate(base / "src", profile, seed=seed, duration_s=SYNTH_SECONDS)
    meta = json.loads(src["manifest.json"].read_bytes())
    package(src["video.mp4"], base / "pkg", meta["recording_id"], profile, "synthetic", "synthetic", "synthetic",
            chat=src["chat.jsonl"], feed=src.get("feed.jsonl"), match_id=meta["match_id"])
    return base / "pkg"


def labels_of(pkg: Path) -> Path:
    """The labels folder generated next to a packaged synthetic recording."""
    return pkg.parent / "src" / "labels"


@pytest.fixture(scope="session")
def sports_recording(tmp_path_factory):
    """A packaged 40 s synthetic sports recording (with chat and feed); labels_of() finds its labels."""
    return _packaged(tmp_path_factory, "sports", 11)


@pytest.fixture(scope="session")
def gear_recording(tmp_path_factory):
    """A packaged 40 s synthetic gear recording (chat, no feed); labels_of() finds its labels."""
    return _packaged(tmp_path_factory, "gear", 12)
