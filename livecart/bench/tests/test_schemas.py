import json

import pytest

from livecart.bench.common import schemas
from livecart.bench.common.schemas import SchemaError

from .conftest import FIXTURES

NAMES = schemas.schema_names()
SYNTH_FILES = {
    "manifest.json": "recording_manifest",
    "rights.json": "rights_record",
    "chat.jsonl": "chat_message",
    "feed.jsonl": "feed_message",
    "catalog.jsonl": "label_catalog_sku",
    "labels/products.jsonl": "product_label",
    "labels/goals.jsonl": "goal_label",
}


def load(kind, name):
    return json.loads((FIXTURES / "schemas" / kind / f"{name}.json").read_text(encoding="utf-8"))


def test_every_schema_is_present():
    assert NAMES == sorted([
        "audio_surge", "capture_entry", "chat_capture", "chat_message", "chat_session", "chat_surge",
        "corpus_manifest", "detection", "event_transition", "fault_schedule", "feed_message", "goal_label",
        "kept_frame", "label_splits", "match_result", "label_catalog_sku", "product_label", "recording_manifest",
        "rights_record", "run_manifest", "score_change", "segment",
    ])


@pytest.mark.parametrize("name", NAMES)
def test_sample_validates(name):
    schemas.validate(name, load("valid", name))


@pytest.mark.parametrize("name", NAMES)
def test_broken_samples_are_rejected_with_a_clear_message(name):
    cases = load("invalid", name)
    assert cases, f"no broken samples for {name}"
    for case in cases:
        with pytest.raises(SchemaError) as exc:
            schemas.validate(name, case["record"], where=f"broken {name}")
        message = str(exc.value)
        assert message.startswith(f"broken {name} does not match {name}:")
        assert case["expect"] in message, message


def test_unknown_schema_name():
    with pytest.raises(KeyError, match="no schema named"):
        schemas.validator("nope")


def test_every_synthetic_file_validates(synth_pair):
    profile, paths, _ = synth_pair
    checked = []
    for file_name, schema in SYNTH_FILES.items():
        if file_name not in paths:
            assert profile == "gear" and file_name in ("feed.jsonl", "labels/goals.jsonl")
            continue
        path = paths[file_name]
        if file_name.endswith(".jsonl"):
            assert schemas.validate_jsonl(schema, path) > 0, f"{file_name} is empty"
        else:
            schemas.validate(schema, json.loads(path.read_bytes()), where=file_name)
        checked.append(file_name)
    assert "labels/products.jsonl" in checked and "manifest.json" in checked
