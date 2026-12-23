"""Shared fixtures.

The OAuth outbound address policy (#264) resolves every host it screens.
Test hosts such as ``idp.example.com`` do not resolve, and CI may have no
DNS at all, so screening is a no-op by default.  A test that exercises the
policy requests the ``real_outbound_policy`` fixture and uses IP literals,
which the policy judges without a lookup.
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def real_outbound_policy():
    """Keep the real OAuth outbound address policy for this test."""
    return None


@pytest.fixture(autouse=True)
def _skip_outbound_screening(request, monkeypatch):
    if "real_outbound_policy" in request.fixturenames:
        return
    from toolregistry_server.oauth import _outbound

    monkeypatch.setattr(_outbound, "screen_url", lambda url, **_: None)


_PUBLIC_TEST_ADDRESS = "93.184.216.34"


@pytest.fixture
def stub_outbound_dns(monkeypatch):
    """Make every host resolve to a public address for the admin panel tests.

    Source registration resolves the host before it opens a connection; the
    tests that use this fixture must not depend on real DNS.  Tests that
    exercise the outbound policy patch ``_netpolicy._resolve`` themselves.
    """
    from toolregistry.transport import netpolicy as _netpolicy

    _netpolicy.clear_address_cache()

    def _resolve(host, port):
        return [_PUBLIC_TEST_ADDRESS]

    async def _resolve_async(host, port, timeout=0):
        return [_PUBLIC_TEST_ADDRESS]

    monkeypatch.setattr(_netpolicy, "_resolve", _resolve)
    monkeypatch.setattr(_netpolicy, "_resolve_async", _resolve_async)
    yield
    _netpolicy.clear_address_cache()
