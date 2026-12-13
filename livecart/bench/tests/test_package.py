"""The packager: same file in, same segments out; segments start on keyframes; decoded
frames match the source."""
import json

import pytest

from livecart.bench.common import canonical, ff, schemas
from livecart.bench.replay.package.packager import PackageError, package


def _package(paths, out, profile, reencode=None):
    rid = json.loads(paths["manifest.json"].read_bytes())["recording_id"]
    return package(paths["video.mp4"], out, rid, profile, "synthetic", "synthetic", "synthetic",
                   chat=paths["chat.jsonl"], feed=paths.get("feed.jsonl"),
                   match_id=f"{rid}_match" if profile == "sports" else None, reencode=reencode)


@pytest.fixture(scope="session")
def packaged(synth_pair, tmp_path_factory):
    profile, a, _ = synth_pair
    base = tmp_path_factory.mktemp(f"pkg_{profile}")
    m1 = _package(a, base / "one", profile)
    m2 = _package(a, base / "two", profile)
    return profile, a, base / "one", base / "two", m1, m2


def test_packaging_twice_gives_identical_segments(packaged):
    _, _, one, two, m1, m2 = packaged
    assert m1 == m2
    assert (one / "hashes.sha256").read_bytes() == (two / "hashes.sha256").read_bytes()
    segs = [f for f in m1["files"] if f.endswith(".ts")]
    assert len(segs) == m1["duration_ms"] // 2000


def test_segments_are_two_seconds_and_start_on_keyframes(packaged):
    _, _, one, _, m1, _ = packaged
    segs = canonical.read_jsonl(one / "video" / "segments.jsonl")
    assert schemas.validate_jsonl("segment", one / "video" / "segments.jsonl") == len(segs)
    assert [s["index"] for s in segs] == list(range(len(segs)))
    assert all(s["keyframe_start"] for s in segs)
    assert all(s["duration_ms"] == 2000 for s in segs)
    assert all(b["start_ms"] == a["start_ms"] + a["duration_ms"] for a, b in zip(segs, segs[1:], strict=False))
    for s in segs:
        assert canonical.sha256_file(one / s["file"]) == s["sha256"] == m1["files"][s["file"]]


def test_decoded_frames_match_the_source(packaged):
    _, src, one, _, m1, _ = packaged
    md5 = lambda lines: [line.rsplit(",", 1)[1].strip() for line in lines]  # noqa: E731
    packaged_frames = (one / "video" / "frames.framemd5").read_text().splitlines()
    assert md5(packaged_frames) == md5(ff.framemd5(src["video.mp4"]))
    assert len(packaged_frames) == m1["frame_count"]


def test_manifest_and_hash_list_cover_every_file(packaged):
    _, _, one, _, m1, _ = packaged
    schemas.validate("recording_manifest", m1)
    on_disk = sorted(p.relative_to(one).as_posix() for p in one.rglob("*") if p.is_file())
    assert sorted(m1["files"]) == [f for f in on_disk if f != "manifest.json"]
    listed = [line.split("  ", 1) for line in (one / "hashes.sha256").read_text().splitlines()]
    assert sorted(name for _, name in listed) == [f for f in on_disk if f not in ("manifest.json", "hashes.sha256")]
    for digest, name in listed:
        assert canonical.sha256_file(one / name) == digest


def test_reencode_is_repeatable_and_keeps_two_second_keyframes(synth_pair, tmp_path):
    profile, a, _ = synth_pair
    if profile != "sports":
        pytest.skip("one profile is enough for the re-encode path")
    m1 = _package(a, tmp_path / "r1", profile, reencode=True)
    m2 = _package(a, tmp_path / "r2", profile, reencode=True)
    assert m1["files"] == m2["files"]
    segs = canonical.read_jsonl(tmp_path / "r1" / "video" / "segments.jsonl")
    assert all(s["keyframe_start"] for s in segs) and all(s["duration_ms"] == 2000 for s in segs)


def test_refuses_an_existing_folder_and_wrong_chat(synth_pair, tmp_path):
    _, a, _ = synth_pair
    (tmp_path / "exists").mkdir()
    with pytest.raises(PackageError, match="already exists"):
        package(a["video.mp4"], tmp_path / "exists", "x", "gear", "synthetic", "synthetic", "synthetic")
    with pytest.raises(PackageError, match="is for"):
        package(a["video.mp4"], tmp_path / "wrong", "someone_else", "gear", "synthetic", "synthetic", "synthetic",
                chat=a["chat.jsonl"])
    assert not (tmp_path / "wrong").exists(), "a failed package leaves nothing behind"
