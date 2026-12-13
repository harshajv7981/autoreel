import math

import pytest

from livecart.bench.common import canonical
from livecart.bench.common.canonical import CanonicalError

from .conftest import FIXTURES

RECORDS = [
    {"b": 1, "a": [True, False, None], "c": {"z": "é\U0001F525", "y": -42}},
    {"text": 'line\nbreak "quoted" \\ tab\t ctrl\x01', "score": 1_000_000, "media_ms": 734_200},
    [],
    {},
    {"small": -(2**63), "big": 2**63 - 1},
]


def test_fixed_input_gives_the_saved_bytes(tmp_path):
    out = tmp_path / "out.jsonl"
    canonical.write_jsonl(out, RECORDS)
    assert out.read_bytes() == (FIXTURES / "canonical_golden.jsonl").read_bytes()


def test_key_order_of_the_input_does_not_matter():
    assert canonical.dumps({"b": 1, "a": 2}) == canonical.dumps({"a": 2, "b": 1}) == b'{"a":2,"b":1}'


def test_tuples_write_like_lists():
    assert canonical.dumps({"x": (1, 2)}) == b'{"x":[1,2]}'


@pytest.mark.parametrize("bad, where", [
    (0.5, "$"),
    ({"score": 0.97}, "$.score"),
    ({"t": [1, 2, float("nan")]}, "$.t[2]"),
    ({"t": math.inf}, "$.t"),
    ({"t": 1.0}, "$.t"),
])
def test_floats_and_nan_are_refused(bad, where):
    with pytest.raises(CanonicalError, match=r"floats are not allowed") as exc:
        canonical.dumps(bad)
    assert str(exc.value).startswith(where + ":")


@pytest.mark.parametrize("bad, message", [
    ({1: "x"}, "keys must be strings"),
    ({"x": 2**63}, "outside the signed 64-bit range"),
    ({"x": b"bytes"}, "type bytes is not allowed"),
    ({"x": {1, 2}}, "type set is not allowed"),
    ({"x": "\ud800"}, "not valid UTF-8"),
])
def test_other_unsafe_values_are_refused(bad, message):
    with pytest.raises(CanonicalError, match=message):
        canonical.dumps(bad)


def test_write_json_ends_in_one_lf(tmp_path):
    out = tmp_path / "m.json"
    canonical.write_json(out, {"a": 1})
    assert out.read_bytes() == b'{"a":1}\n'
    assert canonical.sha256_file(out) == canonical.sha256_bytes(b'{"a":1}\n')
