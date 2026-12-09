"""Windows Credential Manager round-trip (credentials.py).

Skipped off Windows. On Windows these hit the real per-user credential vault,
so they use a distinctive throwaway target and always clean up.
"""

import sys

import pytest

from whatsapp_recall import credentials

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows Credential Manager only")


def test_credential_roundtrip():
    user = "pytest_wr_roundtrip"
    credentials.delete_password(user)
    try:
        assert credentials.load_password(user) is None
        assert credentials.has_password(user) is False
        assert credentials.save_password(user, "pä$$w0rd—✓") is True
        assert credentials.load_password(user) == "pä$$w0rd—✓"
        assert credentials.has_password(user) is True
        # replacing an existing entry
        assert credentials.save_password(user, "second") is True
        assert credentials.load_password(user) == "second"
    finally:
        assert credentials.delete_password(user) is True
    assert credentials.load_password(user) is None


def test_save_empty_password_is_noop():
    assert credentials.save_password("pytest_wr_empty", "") is False
