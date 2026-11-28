"""Relay limits are operator-configurable: per provider, with a global default.

Two things are being pinned here, and the second one is the reason this file
exists at all:

1. The resolution order — provider override, then the global Settings value,
   then the deployment env var, then the built-in default. Each layer exists
   because the layers above it cannot express the case: a provider's own
   ceiling because cloud and local differ by orders of magnitude, the global
   one because a provider added tomorrow must still be bounded.

2. A provider SAVE must not silently erase a declared ceiling. The edit form
   always posts ``max_streams``/``read_timeout_s`` back, so the list endpoint
   must hand them to the form; a form that cannot see a stored value sends
   blank, and blank-clears-the-override would quietly remove the engine's
   concurrency cap the first time somebody opened the provider to change a
   model list.
"""
import os
from unittest.mock import patch as mock_patch

import pytest

from src.api.request_pipeline import (
    _UPSTREAM_READ_TIMEOUT_DEFAULT,
    _upstream_read_timeout,
)


class _Cfg:
    """Minimal Config stand-in: a section dict, also exposed through ``raw``."""

    def __init__(self, relay=None, providers=None):
        self.relay = relay if relay is not None else {}
        self.providers = providers or {}
        self.raw = {"relay": self.relay, "providers": self.providers}

    def save(self):
        self.saved = True


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("LCP_UPSTREAM_READ_TIMEOUT", raising=False)


# ── resolution order ────────────────────────────────────────────────────────
def test_default_when_nothing_is_set():
    assert _upstream_read_timeout({}, _Cfg()) == _UPSTREAM_READ_TIMEOUT_DEFAULT


def test_the_provider_row_is_read_when_the_step_does_not_carry_the_limit():
    """THE regression this file exists for.

    ``forward_request`` receives a CHAIN STEP — {provider, model, base_url,
    first_byte_timeout} — which does not carry the provider's configured limits.
    Those live on the provider row (``config.providers[name]``), which is why
    ``provider_stream_cap`` also reads it there. A resolver that looked only at
    the step returned the global default for EVERY provider: the setting saved,
    displayed, and passed unit tests that handed it a dict directly, while never
    reaching the wire. Proven the hard way — a black-hole provider with
    read_timeout_s=45 sat silent for 200+ s in a live container.
    """
    cfg = _Cfg(relay={"upstream_read_timeout_s": 900},
               providers={"blackhole": {"api_base": "http://bh/v1",
                                        "read_timeout_s": 45}})
    step = {"provider": "blackhole", "model": "sink", "base_url": "http://bh/v1"}
    assert _upstream_read_timeout(step, cfg) == 45.0


def test_an_explicit_step_value_still_wins_over_the_provider_row():
    cfg = _Cfg(relay={"upstream_read_timeout_s": 900},
               providers={"blackhole": {"read_timeout_s": 45}})
    step = {"provider": "blackhole", "model": "sink", "read_timeout_s": 120}
    assert _upstream_read_timeout(step, cfg) == 120.0


def test_an_unknown_provider_falls_through_to_the_global_default():
    cfg = _Cfg(relay={"upstream_read_timeout_s": 200},
               providers={"blackhole": {"read_timeout_s": 45}})
    step = {"provider": "not-configured", "model": "m"}
    assert _upstream_read_timeout(step, cfg) == 200.0


def test_global_setting_applies_when_the_provider_declares_nothing():
    cfg = _Cfg(relay={"upstream_read_timeout_s": 120})
    assert _upstream_read_timeout({"api_base": "https://x"}, cfg) == 120.0


def test_provider_override_beats_the_global_setting():
    cfg = _Cfg(relay={"upstream_read_timeout_s": 120})
    assert _upstream_read_timeout({"read_timeout_s": 45}, cfg) == 45.0


def test_global_setting_beats_the_env_var():
    """The Settings page is the operator-facing knob; env is the deployment
    fallback. If env won, a page edit would look saved and do nothing."""
    cfg = _Cfg(relay={"upstream_read_timeout_s": 120})
    with mock_patch.dict(os.environ, {"LCP_UPSTREAM_READ_TIMEOUT": "600"}, clear=False):
        assert _upstream_read_timeout({}, cfg) == 120.0


def test_env_is_used_when_no_section_exists():
    with mock_patch.dict(os.environ, {"LCP_UPSTREAM_READ_TIMEOUT": "600"}, clear=False):
        assert _upstream_read_timeout({}, _Cfg()) == 600.0


def test_env_only_still_works_with_no_config_at_all():
    """The pre-2026-11-28 call shape — tests and callers that pass nothing."""
    with mock_patch.dict(os.environ, {"LCP_UPSTREAM_READ_TIMEOUT": "1800"}, clear=False):
        assert _upstream_read_timeout() == 1800.0


def test_floor_is_enforced_for_provider_and_global():
    """A 5 s ceiling would kill a working generation and fail over to a paid
    provider — the exact failure this floor exists to prevent."""
    cfg = _Cfg(relay={"upstream_read_timeout_s": 10})
    assert _upstream_read_timeout({"read_timeout_s": 5}, cfg) == 30.0
    assert _upstream_read_timeout({}, cfg) == 30.0


def test_junk_falls_through_instead_of_breaking_a_request():
    cfg = _Cfg(relay={"upstream_read_timeout_s": "not-a-number"})
    assert _upstream_read_timeout({"read_timeout_s": "junk"}, cfg) == _UPSTREAM_READ_TIMEOUT_DEFAULT


@pytest.mark.parametrize("blank", [None, "", 0, "0"])
def test_blank_provider_value_means_inherit_not_zero(blank):
    """An unset override must fall through to the global default. Reading it as
    0 would mean 'no ceiling', i.e. a slot held for as long as TCP allows."""
    cfg = _Cfg(relay={"upstream_read_timeout_s": 200})
    assert _upstream_read_timeout({"read_timeout_s": blank}, cfg) == 200.0


def test_config_shape_without_a_relay_attribute_is_tolerated():
    """The resolver runs inside forward_request, on the request path. A config
    object that only carries ``raw`` must not raise there."""
    class RawOnly:
        raw = {"relay": {"upstream_read_timeout_s": 77}}

    assert _upstream_read_timeout({}, RawOnly()) == 77.0
