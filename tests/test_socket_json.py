import json

import pytest

from simple_network_dashboard.config import encode_socket_json, socket_json_size


@pytest.mark.parametrize("value, expected_size", [("a", 3), ("é", 4), ("😀", 6)])
def test_socket_json_uses_utf8(value, expected_size):
    encoded, size = encode_socket_json(value)
    assert encoded == f'"{value}"'
    assert size == len(encoded.encode("utf-8")) == expected_size
    assert socket_json_size(value) == size


def test_socket_json_falls_back_for_lone_surrogate():
    value = {"text": "é\ud800😀"}
    encoded, size = encode_socket_json(value)
    assert encoded == json.dumps(value, allow_nan=False)
    assert json.loads(encoded) == value
    assert size == len(encoded.encode("utf-8")) == socket_json_size(value)


def test_socket_json_rejects_non_finite_numbers():
    with pytest.raises(ValueError):
        encode_socket_json(float("nan"))
