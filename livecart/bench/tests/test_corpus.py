"""Rights ledger and corpus manifest (milestone 5, plan piece 4)."""
import json
import shutil

import pytest

from livecart.bench.common import canonical
from livecart.bench.replay.corpus import __main__ as corpus_cli
from livecart.bench.replay.corpus import corpus, ledger


def rights(rid="r1", **kw):
    rec = {"schema_version": 1, "rights_id": rid, "owner": "Example", "granted_by": "Example",
           "document_ref": f"DOC-{rid}", "allows": "internal_benchmark", "regions": ["IN"],
           "channels": ["Example_Channel"], "valid_from": "2027-01-01", "expires": "2027-12-31",
           "status": "active"}
    rec.update(kw)
    return rec


def write_ledger(path, *records):
    path.write_bytes(b"".join(canonical.dumps_line(r) for r in records))
    return path


def test_ledger_loads_and_hashes_in_a_stable_order(tmp_path):
    a = ledger.load(write_ledger(tmp_path / "a.jsonl", rights("r1"), rights("r2")))
    b = ledger.load(write_ledger(tmp_path / "b.jsonl", rights("r2"), rights("r1")))
    assert set(a.records) == {"r1", "r2"}
    assert a.sha256 == b.sha256


def test_ledger_reads_a_single_json_record(tmp_path):
    (tmp_path / "r.json").write_text(json.dumps(rights("solo")))
    assert set(ledger.load([tmp_path / "r.json"]).records) == {"solo"}


@pytest.mark.parametrize("records, message", [
    ([rights("r1"), rights("r1")], "appears twice"),
    ([rights("r1", expires="2026-01-01")], "expires before it starts"),
    ([rights("r1", document_ref=None)], "document_ref"),
])
def test_ledger_rejects_bad_records(tmp_path, records, message):
    with pytest.raises(Exception, match=message):
        ledger.load(write_ledger(tmp_path / "bad.jsonl", *records))


@pytest.mark.parametrize("record, kw, expected", [
    (rights(), {}, []),
    (rights(), {"channel": "example_channel"}, []),  # logins are case-insensitive
    (rights(status="revoked"), {}, ["r1 is revoked"]),
    (rights(), {"as_of": "2026-12-31"}, ["r1 starts on 2027-01-01, after 2026-12-31"]),
    (rights(), {"as_of": "2028-01-01"}, ["r1 expired on 2027-12-31"]),
    (rights(expires=None), {"as_of": "2099-01-01"}, []),
    (rights(), {"channel": "someone_else"}, ["r1 doesn't cover channel someone_else"]),
    (rights(), {"use": "clips"}, ["r1 allows internal benchmarking only, not clips"]),
    (rights(allows="internal_benchmark_and_clips"), {"use": "clips"}, []),
    (None, {}, ["no rights record"]),
])
def test_rights_problems(record, kw, expected):
    as_of = kw.pop("as_of", "2027-06-01")
    assert ledger.problems(record, as_of, **kw) == expected


def test_require_refuses_with_the_reason(tmp_path):
    led = ledger.load(write_ledger(tmp_path / "l.jsonl", rights("r1", status="revoked")))
    with pytest.raises(ledger.RightsError, match="refusing: r1 is revoked"):
        ledger.require(led, "r1", "2027-06-01")
    with pytest.raises(ledger.RightsError, match="no rights record nope"):
        ledger.require(led, "nope", "2027-06-01")


def _copy(rec, dst):
    shutil.copytree(rec, dst)
    return dst


def synthetic_ledger(rec):
    """The synthetic generator writes rights.json next to the recording it packaged."""
    return ledger.load([rec.parent / "src" / "rights.json"])


def test_build_passes_on_packaged_recordings(sports_recording, gear_recording, tmp_path):
    root = tmp_path / "corpus"
    _copy(sports_recording, root / "sports")
    _copy(gear_recording, root / "gear")
    led = synthetic_ledger(sports_recording)  # both synthetic recordings share the one "synthetic" record
    manifest, issues = corpus.build(corpus.find_recordings(root), led, "2026-12-14")
    assert issues == {}
    assert manifest["totals"]["recordings"] == 2
    assert manifest["totals"]["duration_ms"]["sports"] > 0 and manifest["totals"]["duration_ms"]["gear"] > 0
    ids = [r["recording_id"] for r in manifest["recordings"]]
    assert ids == sorted(ids)
    h1 = corpus.write(tmp_path / "c1.json", manifest)
    again, _ = corpus.build(corpus.find_recordings(root), led, "2026-12-14")
    assert corpus.write(tmp_path / "c2.json", again) == h1


@pytest.mark.parametrize("damage, expected", [
    (lambda d: (d / "chat.jsonl").write_bytes((d / "chat.jsonl").read_bytes() + b"\n"), "chat.jsonl doesn't match"),
    (lambda d: (d / "extra.txt").write_text("x"), "extra.txt is not listed"),
    (lambda d: (d / "hashes.sha256").unlink(), "hashes.sha256 is listed but missing"),
    (lambda d: (d / "manifest.json").write_text("{}"), "manifest.json"),
])
def test_build_catches_damaged_recordings(sports_recording, tmp_path, damage, expected):
    rec = _copy(sports_recording, tmp_path / "corpus" / "one")
    damage(rec)
    _, issues = corpus.build([rec], synthetic_ledger(sports_recording), "2026-12-14")
    assert any(expected in line for line in issues[rec.as_posix()])


def test_build_reports_rights_and_duplicates(sports_recording, tmp_path):
    a = _copy(sports_recording, tmp_path / "corpus" / "a")
    b = _copy(sports_recording, tmp_path / "corpus" / "b")
    empty = ledger.Ledger({}, "0" * 64)
    _, issues = corpus.build([a, b], empty, "2026-12-14")
    assert "no rights record" in issues[a.as_posix()]
    assert any("also used by a" in line for line in issues[b.as_posix()])


def test_cli_exit_codes(sports_recording, tmp_path, capsys):
    root = tmp_path / "corpus"
    _copy(sports_recording, root / "one")
    good = sports_recording.parent / "src" / "rights.json"
    assert corpus_cli.main(["ledger", "--ledger", str(good), "--as-of", "2026-12-14"]) == 0
    out = tmp_path / "corpus.json"
    assert corpus_cli.main(["build", str(root), "--ledger", str(good), "--out", str(out),
                            "--as-of", "2026-12-14"]) == 0
    assert "corpus sha256 " + canonical.sha256_file(out) in capsys.readouterr().out
    revoked = write_ledger(tmp_path / "revoked.jsonl", {**json.loads(good.read_bytes()), "status": "revoked"})
    assert corpus_cli.main(["ledger", "--ledger", str(revoked), "--as-of", "2026-12-14"]) == 1
    out2 = tmp_path / "corpus2.json"
    assert corpus_cli.main(["build", str(root), "--ledger", str(revoked), "--out", str(out2),
                            "--as-of", "2026-12-14"]) == 1
    assert not out2.exists()
