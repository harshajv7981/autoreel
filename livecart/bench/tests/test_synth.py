"""The synthetic stream: repeatable bytes, labels that match the pixels, and a score
bug that changes exactly where its labels say."""
import itertools
import json

import numpy as np
import pytest

from livecart.bench.common import canonical, ff
from livecart.bench.replay.synth import generate as g
from livecart.bench.replay.synth import sevenseg

TOLERANCE = 40  # per-channel distance from the drawn colour after H.264 encoding
MIN_IOU = 0.9


def iou(a, b):
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    return inter / (a[2] * a[3] + b[2] * b[3] - inter)


def colour_mask(frame, colour):
    return (np.abs(frame.astype(np.int16) - np.array(colour, dtype=np.int16)) <= TOLERANCE).all(axis=2)


@pytest.fixture(scope="session")
def decoded(synth_pair):
    """Decode the video once and collect what the checks need."""
    profile, paths, _ = synth_pair
    labels = canonical.read_jsonl(paths["labels/products.jsonl"])
    colours = {sku: col for sku, _cls, _model, col in g.SKUS[profile]}
    keyframes = {}  # frame index -> [(label_id, sku, box)]
    spans = []  # (first frame, last frame, lane, sku)
    for lab in labels:
        for kf in lab["keyframes"]:
            b = kf["box"]
            keyframes.setdefault(kf["media_ms"] // g.FRAME_MS, []).append(
                (lab["label_id"], lab["sku_id"], (b["x"], b["y"], b["w"], b["h"])))
        lane = next(i for i, (top, bot) in enumerate(g.LANES) if top <= lab["keyframes"][0]["box"]["y"] < bot)
        spans.append((lab["start_ms"] // g.FRAME_MS, lab["end_ms"] // g.FRAME_MS, lane, lab["sku_id"]))

    found, scores, stray = [], [], []
    n = 0
    for n, buf in enumerate(ff.iter_rgb_frames(paths["video.mp4"], g.WIDTH, g.HEIGHT)):
        frame = np.frombuffer(buf, dtype=np.uint8).reshape(g.HEIGHT, g.WIDTH, 3)
        for label_id, sku, box in keyframes.get(n, []):
            lane_top, lane_bot = next((t, b) for t, b in g.LANES if t <= box[1] < b)
            ys, xs = np.nonzero(colour_mask(frame[lane_top:lane_bot], colours[sku]))
            got = None if len(xs) == 0 else (
                int(xs.min()), int(ys.min()) + lane_top, int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))
            found.append((n, label_id, box, got))
        # outside labeled spans, a lane must not show any product colour (beyond a
        # sliver smaller than MIN_VISIBLE_W, which isn't labeled)
        for lane, (top, bot) in enumerate(g.LANES):
            if any(f0 <= n <= f1 and ln == lane for f0, f1, ln, _ in spans):
                continue
            for sku, col in colours.items():
                cols = np.nonzero(colour_mask(frame[top:bot], col).any(axis=0))[0]
                if len(cols) >= g.MIN_VISIBLE_W:
                    stray.append((n, lane, sku, len(cols)))
        if profile == "sports":
            scores.append((sevenseg.read_digit(frame, g.HOME_DIGIT_X, g.DIGIT_Y),
                           sevenseg.read_digit(frame, g.AWAY_DIGIT_X, g.DIGIT_Y)))
    return {"frames": n + 1, "found": found, "scores": scores, "stray": stray, "labels": labels}


def test_two_runs_give_identical_files(synth_pair):
    _, a, b = synth_pair
    assert sorted(a) == sorted(b)
    for name in a:
        assert canonical.sha256_file(a[name]) == canonical.sha256_file(b[name]), name


def test_two_runs_give_identical_per_frame_md5s(synth_pair):
    # Segment hashes arrive with the packager in milestone 2; here the source file
    # and every decoded frame must match.
    _, a, b = synth_pair
    first = ff.framemd5(a["video.mp4"])
    assert first == ff.framemd5(b["video.mp4"])
    assert first == ff.framemd5(a["video.mp4"])  # decoding twice gives the same pixels
    assert len(first) == json.loads(a["manifest.json"].read_bytes())["frame_count"]


def test_manifest_matches_the_files(synth_pair):
    _, paths, _ = synth_pair
    manifest = json.loads(paths["manifest.json"].read_bytes())
    assert set(manifest["files"]) == set(paths) - {"manifest.json"}
    for name, digest in manifest["files"].items():
        assert canonical.sha256_file(paths[name]) == digest, name
    probe = ff.probe(paths["video.mp4"])
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (manifest["width"], manifest["height"])
    assert video["codec_name"] == "h264" and ff.has_audio(paths["video.mp4"])


def test_labels_are_internally_consistent(decoded):
    labels = decoded["labels"]
    assert len(labels) >= 3
    for lab in labels:
        times = [kf["media_ms"] for kf in lab["keyframes"]]
        assert times == sorted(set(times))
        assert times[0] == lab["start_ms"] and times[-1] == lab["end_ms"]
        assert all(t % g.FRAME_MS == 0 for t in times)
        assert all(b - a <= 1000 for a, b in itertools.pairwise(times)), "a keyframe at least once a second"
        for kf in lab["keyframes"]:
            b = kf["box"]
            assert b["x"] + b["w"] <= g.WIDTH and b["y"] + b["h"] <= g.HEIGHT
    assert any(kf["truncated"] for lab in labels for kf in lab["keyframes"]), "some boxes enter from an edge"


def test_label_boxes_match_the_pixels(decoded):
    assert decoded["found"], "no keyframes were checked"
    for n, label_id, box, got in decoded["found"]:
        assert got is not None, f"{label_id} frame {n}: nothing of its colour found"
        assert iou(box, got) >= MIN_IOU, f"{label_id} frame {n}: label {box} vs pixels {got}"


def test_no_unlabeled_products_on_screen(decoded):
    assert decoded["stray"] == []


def test_score_bug_changes_where_the_labels_say(synth_pair, decoded):
    profile, paths, _ = synth_pair
    if profile != "sports":
        pytest.skip("only the sports profile has a score bug")
    scores = decoded["scores"]
    assert len(scores) == decoded["frames"]
    assert None not in {d for pair in scores for d in pair}, "every frame shows a readable score"
    goals = [r for r in canonical.read_jsonl(paths["labels/goals.jsonl"]) if r["kind"] == "goal"]
    assert goals
    expected_changes = {}
    for goal in goals:
        f = goal["score_bug_change_ms"] // g.FRAME_MS
        before = (goal["score_before"]["home"], goal["score_before"]["away"])
        after = (goal["score_after"]["home"], goal["score_after"]["away"])
        assert scores[f - 1] == before, f"{goal['label_id']}: frame {f - 1} shows {scores[f - 1]}"
        assert scores[f] == after, f"{goal['label_id']}: frame {f} shows {scores[f]}"
        expected_changes[f] = after
        assert goal["ball_cross_ms"] < goal["score_bug_change_ms"]
    actual_changes = {n: s for n, s in enumerate(scores) if n > 0 and s != scores[n - 1]}
    assert actual_changes == expected_changes
    assert scores[0] == (0, 0)


def test_feed_and_chat_follow_the_goals(synth_pair):
    profile, paths, _ = synth_pair
    chat = canonical.read_jsonl(paths["chat.jsonl"])
    assert [m["media_ms"] for m in chat] == sorted(m["media_ms"] for m in chat)
    assert all(m["received_media_ms"] > m["media_ms"] for m in chat)
    if profile != "sports":
        return
    goals = [r for r in canonical.read_jsonl(paths["labels/goals.jsonl"]) if r["kind"] == "goal"]
    feed_goals = [m for m in canonical.read_jsonl(paths["feed.jsonl"]) if m["kind"] == "goal"]
    assert [(m["team"], m["score_after"]) for m in feed_goals] == [
        (r["scoring_team"], r["score_after"]) for r in goals]
    for goal in goals:
        t = goal["score_bug_change_ms"]
        burst = [m for m in chat if t < m["media_ms"] <= t + 8000 and m["text"] in g.CHAT_GOAL]
        assert len(burst) >= 8, f"chat burst after {goal['label_id']} has {len(burst)} messages"
