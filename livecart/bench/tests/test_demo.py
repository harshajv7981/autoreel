"""The demo page: it shows what the recorded run decided, when it decided it, and nothing else."""
import json
import re

import numpy as np
import pytest

from livecart.bench.harness import demo

BOX = {"x": 10, "y": 20, "w": 300, "h": 200}


def lines(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def det(ms, cls, score, sku=None):
    return {"box": BOX, "class": cls, "frame_ms": ms, "score": score, "sku_id": sku, "stream": "s",
            "detector": "yoloe"}


@pytest.fixture
def made(tmp_path):
    run, cat = tmp_path / "run", tmp_path / "cat"
    run.mkdir()
    cat.mkdir()
    lines(run / "frames.jsonl", [{"media_ms": t, "stream": "s"} for t in (0, 500, 1000, 1500)])
    lines(run / "detections.jsonl", [
        det(0, "gaming_mouse", 900000, "m"), det(0, "webcam", 120000),
        det(500, "gaming_mouse", 900000, "m"), det(500, "mechanical_keyboard", 310000),
        det(1500, "headset", 800000, "h"),
    ])
    event = {"kind": "product", "stream": "s", "sku": "m"}
    lines(run / "events.jsonl", [
        {"type": "run_manifest", "streams": ["s"]},
        event | {"event_id": "1", "to": "CANDIDATE", "media_ms": 0},
        event | {"event_id": "1", "to": "RESOLVED", "media_ms": 500},
        event | {"event_id": "2", "sku": "h", "to": "CANDIDATE", "media_ms": 1500},
    ])
    photos = [{"file": f"m{i}.jpg", "sku_id": "m", "class": "gaming_mouse", "author": f"</script>{i}",
               "licence": "CC0", "page": f"https://example.org/{i}", "title": f"m{i}"} for i in range(6)]
    lines(cat / "photos.jsonl", photos)
    for p in photos:
        (cat / p["file"]).write_bytes(b"photo " + p["file"].encode())
    np.savez(cat / "vectors.npz", files=[p["file"] for p in photos], v=np.zeros((6, 2)))
    (cat / "names.json").write_text('{"m": ["Maker", "Mouse"]}')
    (tmp_path / "v.mp4").write_bytes(b"video")
    return run, cat, tmp_path / "v.mp4"


def test_a_box_gets_its_name_only_once_the_event_resolved(made):
    frames = dict(demo.collect(made[0], made[1])["frames"])
    assert [b[4:] for b in frames[0]] == [["gaming_mouse", None]]
    assert ["gaming_mouse", "m"] in [b[4:] for b in frames[500]]
    # named by the matcher, but its event never resolved
    assert [b[4:] for b in frames[1500]] == [["headset", None]]


def test_boxes_use_the_detectors_own_cutoffs_and_clear_when_nothing_is_there(made):
    frames = dict(demo.collect(made[0], made[1])["frames"])
    assert "mechanical_keyboard" in [b[4] for b in frames[500]]  # 0.31, over the keyboard cutoff of 0.30
    assert frames[1000] == []


def test_products_are_the_resolved_ones_with_catalog_photos_only(made):
    (p,) = demo.collect(made[0], made[1])["products"]
    assert (p["maker"], p["name"], p["first_ms"], p["ms"]) == ("Maker", "Mouse", 0, 500)
    photos, _, _, _, _ = demo.load(made[1])
    catalog = [q["file"] for q, k in zip(photos, demo.split(photos), strict=True) if k]
    assert 0 < len(catalog) < 6
    assert [q["file"] for q in p["photos"]] == catalog
    last = demo.collect(made[0], made[1], first=[catalog[-1]])["products"][0]["photos"]
    assert last[0]["file"] == catalog[-1] and len(last) == len(catalog)


def test_a_first_photo_that_is_not_in_the_catalog_is_an_error(made):
    with pytest.raises(ValueError, match="nope.jpg"):
        demo.collect(made[0], made[1], first=["nope.jpg"])


def test_a_run_with_several_streams_is_refused(made):
    lines(made[0] / "events.jsonl", [{"type": "run_manifest", "streams": ["a", "b"]}])
    with pytest.raises(ValueError, match="one stream"):
        demo.collect(made[0], made[1])


def test_the_page_is_one_file_and_its_data_cannot_end_the_script(made, tmp_path):
    out = tmp_path / "demo.html"
    demo.main([str(made[0]), "--video", str(made[2]), "--catalog", str(made[1]), "--out", str(out)])
    page = out.read_text()
    assert page.count("</script>") == 1
    data = json.loads(re.search(r"const D = (.*);\n", page)[1])
    assert data["products"][0]["photos"][0]["author"].startswith("</script>")
    assert data["video"].startswith("data:video/mp4;base64,")
    assert not re.search(r"""(src|href)=["']?(https?:)?//""", page)  # nothing loads from elsewhere
