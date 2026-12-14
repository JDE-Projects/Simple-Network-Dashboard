"""Tests for SNMP localized credential handling."""

import pytest

from simple_network_dashboard.snmp_poller import (
    SnmpV2cCommunity,
    SnmpV3Keys,
    make_localized_keys,
)

ENGINE_ID = bytes.fromhex("000000000000000000000002")


def test_rfc_3414_localized_key():
    auth, _ = make_localized_keys("SHA", "AES-128", "maplesyrup", "maplesyrup", ENGINE_ID)
    assert auth.hex() == "6695febc9288e36282235fc7151f128497b38f3f"


@pytest.mark.parametrize("protocol,length", [("SHA", 20), ("SHA-224", 28), ("SHA-256", 32), ("SHA-384", 48), ("SHA-512", 64)])
def test_localized_key_lengths(protocol, length):
    auth, privacy = make_localized_keys(protocol, "AES-128", "maplesyrup", "maplesyrup", ENGINE_ID)
    assert len(auth) == length
    assert len(privacy) == 16


@pytest.mark.parametrize("auth,privacy", [("MD5", "AES-128"), ("SHA", "DES"), ("SHA", "AES-256"), ("unknown", "AES-128")])
def test_unsupported_protocols(auth, privacy):
    with pytest.raises(ValueError):
        make_localized_keys(auth, privacy, "maplesyrup", "maplesyrup", ENGINE_ID)


def test_credentials_repr_hides_secrets():
    keys = SnmpV3Keys("user", "SHA", "AES-128", ENGINE_ID, b"distinctauth", b"distinctpriv")
    assert "distinctauth" not in repr(keys)
    assert "distinctpriv" not in repr(keys)
    assert "distinctcommunity" not in repr(SnmpV2cCommunity("distinctcommunity"))
