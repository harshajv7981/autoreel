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
