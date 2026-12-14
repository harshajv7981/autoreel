"""Milestone 6: the label tools (validators, agreement, splits, coverage, CVAT, SKU page, check)."""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.labels import agreement, attach, check, coverage, cvat, labelset, splits, validate
from livecart.bench.labels.__main__ import main as cli

from .conftest import FIXTURES, labels_of, needs_ffmpeg

CVAT = FIXTURES / "cvat"
SKU = "lbl_sku_fixture_headset_black"


# ---------- hand-made data (no ffmpeg) ----------

def manifest(rid, category="gear", duration_ms=60_000, channel=None, match_id=None):
    return {"schema_version": 1, "recording_id": rid, "category": category, "duration_ms": duration_ms,
            "width": 640, "height": 360, "fps": {"num": 25, "den": 1}, "frame_count": duration_ms // 40,
            "rights_id": "synthetic", "match_id": match_id,
            "source": {"kind": "synthetic", "platform": "synthetic", "channel": channel}}


def write_rec(root: Path, m: dict) -> Path:
    d = root / m["recording_id"]
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return d


def kf(ms, x=100, y=100, w=50, h=40):
    return {"media_ms": ms, "box": {"x": x, "y": y, "w": w, "h": h}, "occluded": False, "truncated": False,
            "blurred": False}


def product(lid, rid="g1", cls="headset", sku=SKU, kfs=None, double=False, brand=None, model=None):
    kfs = kfs or [kf(1000), kf(1500, x=110), kf(2000, x=120)]
    return {"schema_version": 1, "label_id": lid, "recording_id": rid, "class": cls, "sku_id": sku,
            "brand": brand, "model": model, "start_ms": kfs[0]["media_ms"], "end_ms": kfs[-1]["media_ms"],
            "shot_type": "close", "keyframes": kfs, "annotator": "alice", "double_labeled": double}


def goal(lid, before, after, team="home", kind="goal", cross=10_000, bug=12_000, minute=10, rid="s1", match="m1"):
    return {"schema_version": 1, "label_id": lid, "recording_id": rid, "match_id": match, "kind": kind,
            "stood": kind == "goal", "scoring_team": team, "scorer": None, "match_minute": minute,
            "ball_cross_ms": cross, "score_bug_change_ms": bug,
            "score_before": {"home": before[0], "away": before[1]},
            "score_after": {"home": after[0], "away": after[1]}, "replay_spans": [], "annotator": "alice"}


CATALOG = [json.loads(line) for line in (CVAT / "catalog.jsonl").read_text().splitlines()]
RECS = {"g1": manifest("g1", channel="chan_a"), "s1": manifest("s1", "sports", match_id="m1")}


def problems(products=(), goals=(), results=(), catalog=CATALOG, recs=None):
    ls = labelset.LabelSet(Path("."), catalog=list(catalog), products=list(products), goals=list(goals),
                           results=list(results))
    return validate.validate(ls, recs or RECS)["problems"]


def test_hand_made_set_is_valid():
    assert problems([product("p1"), product("p2", sku=None, brand="Acme")],
                    [goal("g1", (0, 0), (1, 0)), goal("g2", (1, 0), (1, 1), team="away", cross=20_000, bug=21_000,
                                                      minute=20)]) == []
    for p in (product("p1"),):
        schemas.validate("product_label", p, "p1")


@pytest.mark.parametrize("change, expect", [
    (lambda p: p["keyframes"][1]["box"].update(x=600), "outside the"),
    (lambda p: p.update(keyframes=[kf(1000), kf(2500, x=300)], end_ms=2500), "no keyframe in between"),
    (lambda p: p.update(**{"class": "ball"}), "doesn't belong in a gear recording"),
    (lambda p: p.update(sku_id="lbl_sku_nope"), "not in the catalog"),
    (lambda p: p.update(sku_id=None, brand=None), "no SKU and no brand"),
    (lambda p: p.update(**{"class": "gaming_mouse"}), "is a headset"),
    (lambda p: p.update(brand="Other"), "differs from the catalog"),
    (lambda p: p.update(end_ms=1800), "the first and last keyframes"),
    (lambda p: p["keyframes"].reverse(), "not strictly increasing"),
    (lambda p: p.update(recording_id="nope"), "no recording nope"),
])
def test_product_problems(change, expect):
    p = product("p1")
    change(p)
    found = problems([p])
    assert any(expect in f for f in found), found


def test_still_box_may_have_sparse_keyframes_and_ids_are_unique():
    assert problems([product("p1", kfs=[kf(1000), kf(5000)])]) == []
    assert any("appears more than once" in f for f in problems([product("p1"), product("p1")]))
    assert any("appears twice" in f for f in problems(catalog=CATALOG * 2))


@pytest.mark.parametrize("g, expect", [
    (goal("g1", (0, 0), (2, 0)), "makes it (1, 0)"),
    (goal("g1", (0, 0), (0, 0), kind="disallowed"), None),
    (dict(goal("g1", (0, 0), (0, 0), kind="disallowed"), stood=True), "can't have stood"),
    (goal("g1", (0, 0), (0, 0), kind="near_miss", bug=None), None),
    (goal("g1", (0, 0), (0, 0), kind="near_miss"), "no score bug change"),
    (goal("g1", (0, 0), (1, 0), bug=9_000), "before the ball crosses"),
    (dict(goal("g1", (0, 0), (1, 0)), replay_spans=[{"start_ms": 9_000, "end_ms": 11_000}]), "replay span"),
    (goal("g1", (0, 0), (1, 0), cross=70_000, bug=71_000), "after the end"),
    (goal("g1", (0, 0), (1, 0), match="m2"), "the recording is of m1"),
    (goal("g1", (0, 0), (1, 0), rid="g1", match=None), "not a sports recording"),
])
def test_goal_problems(g, expect):
    found = problems(goals=[g])
    if expect is None:
        assert found == []
    else:
        assert any(expect in f for f in found), found


def test_goals_chain_and_match_the_final_score():
    g1, g2 = goal("g1", (0, 0), (1, 0)), goal("g2", (0, 0), (0, 1), team="away", cross=20_000, bug=21_000, minute=30)
    assert any("left it at (1, 0)" in f for f in problems(goals=[g1, g2]))
    result = {"schema_version": 1, "match_id": "m1", "final_score": {"home": 2, "away": 0},
              "covers_whole_match": True, "source": "labeler", "source_ref": None}
    assert any("final score is (2, 0)" in f for f in problems(goals=[g1], results=[result]))
    assert problems(goals=[g1], results=[dict(result, covers_whole_match=False)]) == []
    assert any("no recording of match m9" in f for f in problems(results=[dict(result, match_id="m9")]))


def test_labelset_reports_bad_lines(tmp_path):
    (tmp_path / "products.jsonl").write_text(canonical.dumps_line(product("p1")).decode() + "{not json\n"
                                             + json.dumps({"label_id": "x"}) + "\n", encoding="utf-8")
    ls = labelset.load(tmp_path, CVAT / "catalog.jsonl")
    assert len(ls.products) == 1 and len(ls.catalog) == 1
    assert ls.problems[0].startswith("products.jsonl line 2: not JSON")
    assert ls.problems[1].startswith("products.jsonl line 3:")


# ---------- agreement ----------

def test_agreement_copy_passes_and_changes_fail():
    first = [product(f"p{i}", double=i < 2) for i in range(10)]
    second = [dict(copy.deepcopy(p), label_id=p["label_id"] + "_b") for p in first[:2]]
    r = agreement.products(first, second)
    assert r["passed"] and r["box_agreement_pm"] == 1000 and r["sku_agreement_pm"] == 1000 and r["share_pm"] == 200

    shifted = copy.deepcopy(second)
    for k in shifted[0]["keyframes"]:
        k["box"]["x"] += 30  # IoU 20/80 = 0.25
    r = agreement.products(first, shifted)
    assert not r["passed"] and r["box_agreement_pm"] == 500 and r["disagreements"]

    other = copy.deepcopy(second)
    other[1]["sku_id"] = None
    other[1]["brand"] = "Acme"
    r = agreement.products(first, other)
    assert not r["passed"] and r["sku_agreement_pm"] == 500

    r = agreement.products(first, second[:1])  # one double-labeled item has no second label
    assert not r["passed"] and r["unmatched"] == ["p1"] and r["sku_agreement_pm"] == 500

    few = [product(f"p{i}", double=i < 1) for i in range(20)]
    r = agreement.products(few, [dict(few[0], label_id="b")])
    assert not r["passed"] and r["share_pm"] == 50


def test_box_iou_and_goal_agreement():
    assert agreement.box_iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1
    assert agreement.box_iou((0, 0, 10, 10), (5, 0, 10, 10)) == agreement.Fraction(1, 3)
    first = [goal("g1", (0, 0), (1, 0))]
    second = [dict(goal("g1", (0, 0), (1, 0), cross=11_500, bug=12_000), label_id="g1b")]
    assert agreement.goals(first, second) == {"second_pass": 1, "matched": 1, "same_team": 1,
                                              "max_ball_cross_offset_ms": 1500}


# ---------- splits ----------

def corpus_recs():
    recs = {}
    for i in range(10):  # 10 channels, two streams each
        for j in range(2):
            m = manifest(f"gear_{i}_{j}", channel=f"Chan_{i}")
            recs[m["recording_id"]] = m
    for i in range(10):
        m = manifest(f"match_{i}", "sports", match_id=f"m{i}")
        recs[m["recording_id"]] = m
    return recs


def test_splits_are_by_group_deterministic_and_balanced():
    recs = corpus_recs()
    a, pa = splits.make(recs, "0" * 64, seed=3)
    b, _ = splits.make(recs, "0" * 64, seed=3)
    assert pa == [] and a == b
    assert splits.make(recs, "0" * 64, seed=4)[0]["held_out_sha256"] != a["held_out_sha256"]
    for g in a["groups"]:
        if g["category"] == "gear":
            assert g["group"].startswith("channel:chan_") and len(g["recordings"]) == 2
        else:
            assert g["group"].startswith("match:")
    s = splits.summary(a)
    for cat in ("gear_ms", "sports_ms"):
        assert s["held_out"][cat] == s["calibrate"][cat] == 2 * 60_000 * (2 if cat == "gear_ms" else 1)
        assert s["fit"][cat] == 6 * 60_000 * (2 if cat == "gear_ms" else 1)
    assert splits.verify(a, recs, None) == ["splits: not frozen (no held_out.lock)"]
    assert splits.verify(a, recs, a["held_out_sha256"] + "\n") == []


def test_splits_verify_catches_problems_and_extend_keeps_held_out(tmp_path):
    recs = corpus_recs()
    made, _ = splits.make(recs, "0" * 64, seed=3)
    splits.write(tmp_path, made, freeze=True)
    lock = splits.read_lock(tmp_path)
    more = dict(recs)
    for i in range(10, 20):
        m = manifest(f"match_{i}", "sports", match_id=f"m{i}")
        more[m["recording_id"]] = m
    assert any("run make --extend" in p for p in splits.verify(made, more, lock))
    ext, problems = splits.make(more, "1" * 64, seed=3, previous=made)
    assert problems == [] and ext["held_out_sha256"] == made["held_out_sha256"]
    assert splits.verify(ext, more, lock) == []
    new = {g["group"]: g["split"] for g in ext["groups"]}
    assert all(new[f"match:m{i}"] != "held_out" for i in range(10, 20))
    tampered = copy.deepcopy(made)
    fit = next(g for g in tampered["groups"] if g["split"] == "fit")
    fit["split"] = "held_out"
    found = splits.verify(tampered, recs, lock)
    assert any("doesn't match the held-out" in p for p in found)
    tampered["held_out_sha256"] = splits.held_out_sha256(tampered["groups"])
    assert any("differs from the frozen one" in p for p in splits.verify(tampered, recs, lock))
    moved = copy.deepcopy(made)
    moved["groups"][0]["recordings"].append(moved["groups"][1]["recordings"][0])
    assert any("is in both" in p for p in splits.verify(moved, recs, lock))


# ---------- coverage ----------

def test_coverage_counts_and_targets():
    recs = {"g1": manifest("g1", duration_ms=3_600_000), "s1": manifest("s1", "sports", match_id="m1")}
    c = coverage.coverage(recs, [product("p1"), product("p2", cls="ball")],
                          [goal("a", (0, 0), (1, 0)), goal("b", (1, 0), (1, 0), kind="disallowed")])
    assert c["have"]["total_ms"] == 3_660_000 and c["have"]["matches"] == 1 and c["have"]["goals"] == 1
    assert c["have"]["disallowed"] == 1 and c["have"]["per_class"]["headset"] == 1
    assert not c["met"] and "goals" in c["short_of"] and len(c["have"]["per_class"]) == 12
    assert "12 of 12 classes under 150" in coverage.describe_short(c)
    many = {f"r{i}": manifest(f"r{i}", "gear" if i < 120 else "sports", 3_600_000, match_id=f"m{i}")
            for i in range(300)}
    prods = [product(f"p{i}", cls=c) for i, c in enumerate(list(validate.GEAR_CLASSES + validate.SPORTS_CLASSES)
                                                            * 250)]
    goals = [goal(f"g{i}", (0, 0), (1, 0)) for i in range(300)]
    assert coverage.coverage(many, prods, goals)["met"]


# ---------- CVAT ----------

def fixture_products():
    return cvat.from_cvat((CVAT / "task.xml").read_bytes(), cvat.read_manifest(CVAT), "alice", CATALOG)


def test_cvat_fixture_converts():
    out = {p["label_id"]: p for p in fixture_products()}
    assert sorted(out) == ["cvat_fixture_cvat_t0000_1", "cvat_fixture_cvat_t0000_2", "cvat_fixture_cvat_t0001_1",
                           "cvat_fixture_cvat_t0002_1"]
    a = out["cvat_fixture_cvat_t0000_1"]  # left at frame 3, came back at 30
    assert (a["sku_id"], a["brand"], a["model"], a["shot_type"]) == (SKU, "Fixture", "H1", "close")
    assert [k["media_ms"] for k in a["keyframes"]] == [0, 80]  # frame 1 was not a keyframe
    assert a["keyframes"][0]["box"] == {"x": 0, "y": 20, "w": 96, "h": 100} and a["keyframes"][0]["truncated"]
    assert out["cvat_fixture_cvat_t0000_2"]["start_ms"] == 1200
    m = out["cvat_fixture_cvat_t0001_1"]  # keyframes 2.4 s apart: in-between boxes kept
    assert [k["media_ms"] for k in m["keyframes"]] == [0, 1000, 2000, 2400]
    assert (m["sku_id"], m["brand"], m["model"]) == (None, "Acme", "M1")
    mic = out["cvat_fixture_cvat_t0002_1"]
    assert mic["keyframes"][0] == {"media_ms": 4000, "box": {"x": 500, "y": 11, "w": 60, "h": 80},
                                   "occluded": True, "truncated": False, "blurred": True}
    recs = validate.recordings_info([CVAT])
    ls = labelset.LabelSet(CVAT, catalog=CATALOG, products=list(out.values()))
    assert validate.validate(ls, recs)["problems"] == []


def test_cvat_round_trip_and_errors():
    first = fixture_products()
    m = cvat.read_manifest(CVAT)
    back = cvat.from_cvat(cvat.to_cvat(first, m), m, "alice", CATALOG)
    strip = [{k: v for k, v in p.items() if k != "label_id"} for p in first]
    assert sorted(strip, key=json.dumps) == sorted(({k: v for k, v in p.items() if k != "label_id"} for p in back),
                                                   key=json.dumps)
    with pytest.raises(cvat.CvatError, match="not XML"):
        cvat.from_cvat(b"<annotations>", m, "alice")
    with pytest.raises(cvat.CvatError, match="CVAT for images"):
        cvat.from_cvat(b"<annotations><image id='0'/></annotations>", m, "alice")
    with pytest.raises(cvat.CvatError, match="annotator"):
        cvat.from_cvat(b"<annotations/>", m, "Alice Smith")
    bad = (CVAT / "task.xml").read_bytes().replace(b'label="microphone"', b'label="laptop"')
    with pytest.raises(cvat.CvatError, match="track 2"):
        cvat.from_cvat(bad, m, "alice")
    assert cvat.frame_ms(1, {"num": 30000, "den": 1001}) == 33 and cvat.ms_frame(33, {"num": 30000, "den": 1001}) == 1


def test_cvat_cli_import_and_validate(tmp_path, capsys):
    labels = tmp_path / "labels"
    labels.mkdir()
    (labels / "catalog.jsonl").write_bytes((CVAT / "catalog.jsonl").read_bytes())
    args = ["cvat", "import", str(CVAT / "task.xml"), str(CVAT), "--labels", str(labels), "--annotator", "alice"]
    assert cli(args) == 0 and cli(args) == 0  # importing twice replaces, never doubles
    assert len(canonical.read_jsonl(labels / "products.jsonl")) == 4
    assert cli(args + ["--second"]) == 0
    assert len(canonical.read_jsonl(labels / "second" / "products.jsonl")) == 4
    assert cli(["validate", str(CVAT), "--labels", str(labels)]) == 0
    assert cli(["cvat", "export", str(CVAT), "--labels", str(labels), "--out", str(tmp_path / "x.xml")]) == 0
    assert b"<track" in (tmp_path / "x.xml").read_bytes()
    rows = canonical.read_jsonl(labels / "products.jsonl")
    rows[0]["sku_id"] = "lbl_sku_missing"
    canonical.write_jsonl(labels / "products.jsonl", rows)
    capsys.readouterr()
    assert cli(["validate", str(CVAT), "--labels", str(labels)]) == 1
    assert "not in the catalog" in capsys.readouterr().out


def test_splits_cli(tmp_path, capsys):
    labels = tmp_path / "labels"
    labels.mkdir()
    recs = [write_rec(tmp_path / "recs", m) for m in corpus_recs().values()]
    root = str(tmp_path / "recs")
    assert cli(["splits", "verify", root, "--labels", str(labels)]) == 1
    assert cli(["splits", "make", root, "--labels", str(labels), "--seed", "3", "--freeze"]) == 0
    assert cli(["splits", "verify", root, "--labels", str(labels)]) == 0
    assert cli(["splits", "make", root, "--labels", str(labels), "--seed", "3"]) == 2
    write_rec(tmp_path / "recs", manifest("match_new", "sports", match_id="mnew"))
    assert cli(["splits", "verify", root, "--labels", str(labels)]) == 1
    assert cli(["splits", "make", root, "--labels", str(labels), "--seed", "3", "--extend"]) == 0
    assert cli(["splits", "verify", root, "--labels", str(labels)]) == 0
    assert len(recs) == 30


# ---------- the SKU page ----------

def test_attach_apply_and_log(tmp_path):
    labels = tmp_path / "labels"
    labels.mkdir()
    rows = fixture_products()
    for p in rows:
        p.update(sku_id=None, brand="Someone", model=None)
    labelset.write_products(labels, rows)
    page = attach.AttachPage(labels, [CVAT], CVAT / "catalog.jsonl", annotator="alice")
    page.apply("cvat_fixture_cvat_t0000_1", SKU, None, None)
    got = {p["label_id"]: p for p in labelset.load(labels).products}["cvat_fixture_cvat_t0000_1"]
    assert (got["sku_id"], got["brand"], got["model"]) == (SKU, "Fixture", "H1")
    log = canonical.read_jsonl(labels / "attach_log.jsonl")
    assert log[0]["before"]["sku_id"] is None and log[0]["after"]["sku_id"] == SKU and log[0]["by"] == "alice"
    with pytest.raises(ValueError, match="is a headset, not a gaming_mouse"):
        page.apply("cvat_fixture_cvat_t0001_1", SKU, None, None)
    with pytest.raises(ValueError, match="give a SKU"):
        page.apply("cvat_fixture_cvat_t0001_1", None, None, None)
    page.apply("cvat_fixture_cvat_t0001_1", None, "Acme", "M2")
    assert validate.validate(labelset.load(labels, CVAT / "catalog.jsonl"),
                             validate.recordings_info([CVAT]))["problems"] == []


def test_attach_page_over_http(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    labels = tmp_path / "labels"
    labels.mkdir()
    labelset.write_products(labels, fixture_products())
    page = attach.AttachPage(labels, [CVAT], CVAT / "catalog.jsonl")

    async def go():
        async with TestClient(TestServer(page.app())) as client:
            body = await (await client.get("/")).text()
            assert page.token in body and "4 appearances, 2 without a SKU" in body
            assert body.index("cvat_fixture_cvat_t0001_1") < body.index('id="cvat_fixture_cvat_t0000_1"')
            r = await client.post("/attach", data={"label_id": "cvat_fixture_cvat_t0002_1", "sku_id": "",
                                                   "brand": "Acme", "model": "Mic 3", "token": "wrong"})
            assert r.status == 403
            r = await client.post("/attach", data={"label_id": "cvat_fixture_cvat_t0002_1", "sku_id": "",
                                                   "brand": "Acme", "model": "Mic 3", "token": page.token},
                                  allow_redirects=False)
            assert r.status == 303
            r = await client.post("/attach", data={"label_id": "cvat_fixture_cvat_t0002_1", "sku_id": SKU,
                                                   "token": page.token}, allow_redirects=False)
            assert r.status == 400 and "not a microphone" in await r.text()
            page.allowed_hosts = {"127.0.0.1:1"}
            assert (await client.get("/")).status == 403

    asyncio.run(go())
    mic = {p["label_id"]: p for p in labelset.load(labels).products}["cvat_fixture_cvat_t0002_1"]
    assert mic["model"] == "Mic 3"


@needs_ffmpeg
def test_attach_thumbnail_from_packaged_segments(gear_recording, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    labels = tmp_path / "labels"
    labels.mkdir()
    products = canonical.read_jsonl(labels_of(gear_recording) / "products.jsonl")
    labelset.write_products(labels, products)
    page = attach.AttachPage(labels, [gear_recording], labels_of(gear_recording).parent / "catalog.jsonl")

    async def go():
        async with TestClient(TestServer(page.app())) as client:
            r = await client.get(f"/thumb/{products[0]['label_id']}.jpg")
            assert r.status == 200 and (await r.read())[:2] == b"\xff\xd8"
            assert (await client.get("/thumb/nope.jpg")).status == 404

    asyncio.run(go())


# ---------- synthetic recordings and the gate's check ----------

def synthetic_labels(tmp_path, *pkgs):
    labels = tmp_path / "labels"
    labels.mkdir()
    products, goals, catalog = [], [], {}
    for pkg in pkgs:
        products += canonical.read_jsonl(labels_of(pkg) / "products.jsonl")
        if (labels_of(pkg) / "goals.jsonl").exists():
            goals += canonical.read_jsonl(labels_of(pkg) / "goals.jsonl")
        catalog.update((c["sku_id"], c) for c in canonical.read_jsonl(labels_of(pkg).parent / "catalog.jsonl"))
    labelset.write_products(labels, products)
    canonical.write_jsonl(labels / "goals.jsonl", goals)
    canonical.write_jsonl(labels / "catalog.jsonl", [catalog[k] for k in sorted(catalog)])
    return labels


@needs_ffmpeg
def test_synthetic_labels_validate(sports_recording, gear_recording, tmp_path):
    labels = synthetic_labels(tmp_path, sports_recording, gear_recording)
    result = validate.validate(labelset.load(labels), validate.recordings_info([sports_recording, gear_recording]))
    assert result["problems"] == [] and result["counts"]["products"] > 0 and result["counts"]["goals"] > 0


@needs_ffmpeg
def test_check_synthetic_and_real_modes(sports_recording, gear_recording, tmp_path, capsys):
    labels = synthetic_labels(tmp_path, sports_recording, gear_recording)
    recs = [sports_recording, gear_recording]
    ledger = labels_of(sports_recording).parent / "rights.json"
    day = "2026-12-14"
    r = check.run(recs, [ledger], labels, as_of=day, targets=False)
    assert r["passed"] and r["deciding"] == ["corpus", "labels_valid"]
    assert not r["checks"]["coverage"]["passed"] and r["checks"]["splits"]["problems"] == ["no splits.json yet"]
    assert "PASSED" in check.render_md(r)
    assert not check.run(recs, [ledger], labels, as_of=day)["passed"]  # real mode: coverage, splits, agreement

    rows = canonical.read_jsonl(labels / "goals.jsonl")
    rows[0]["score_after"] = {"home": 5, "away": 5}
    canonical.write_jsonl(labels / "goals.jsonl", rows)
    r = check.run(recs, [ledger], labels, as_of=day, targets=False)
    assert not r["passed"] and not r["checks"]["labels_valid"]["passed"]
    args = ["check", str(sports_recording), str(gear_recording), "--labels", str(labels), "--ledger", str(ledger),
            "--as-of", day, "--synthetic"]
    assert cli(args) == 1 and "NOT MET" in capsys.readouterr().out
    assert not check.run(recs, [ledger], labels, as_of="2026-01-01", targets=False)["checks"]["corpus"]["passed"]
