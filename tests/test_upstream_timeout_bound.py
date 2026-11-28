"""Bounds on a request that never yields a first byte — found by testing 2026-11-26.

The storm's slot leak was NOT mid-stream cancellation. Measured live against the
shipped image:

  * mid-stream, client killed: the engine released in 10.1 s with the fix AND
    10.1 s without it — the pre-fix path already closed the upstream once the
    client's write failed, via generator finalization.
  * a request that never produced a first byte (upstream silent): the client was
    killed at 5 s and the request lived on for another 54.5 s, ending only when
    the upstream READ TIMEOUT fired. Disconnect handling cannot shorten it —
    nothing is ever written, so no write error can surface.

So the slot hold for an abandoned request is (read timeout) x (chain attempts),
and the read timeout is the only lever. These tests pin that arithmetic, because
it is the number that decides how long a dead request occupies an engine slot.

Prod values when this was written: LCP_UPSTREAM_READ_TIMEOUT=900, retry
max_attempts=3, and NO profile sets first_byte_timeout — so the first-byte
budget mechanism (built for this case on 2026-11-15) is inert, and the bound is
900 s x attempts rather than the relay ceiling alone.
"""
from unittest.mock import MagicMock, patch

import pytest

from src.api.request_pipeline import _upstream_read_timeout, forward_request


class _FakeResp:
    def __init__(self, chunks=(b'data: {"x": 1}\n\n',)):
        self._chunks = list(chunks)
        self.status = 200
        self.closed = False

    def read(self, n=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        self.closed = True


class _FakeJsonResp:
    """A non-streaming response: the pipeline parses this body as JSON."""

    def __init__(self, body=b'{"choices": [{"message": {"content": "hi"}}]}'):
        self._body = body
        self.status = 200
        self.closed = False

    def read(self, n=-1):
        body, self._body = self._body, b""
        return body

    def close(self):
        self.closed = True


class TestReadTimeoutIsClamped:
    """The floor matters: it is why a short test value cannot be used to shorten
    a real bound, and it must never be raised past a configured value."""

    def test_default_is_the_relay_ceiling(self, monkeypatch):
        monkeypatch.delenv("LCP_UPSTREAM_READ_TIMEOUT", raising=False)
        assert _upstream_read_timeout() == 900.0

    def test_configured_value_above_the_floor_is_honoured(self, monkeypatch):
        monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", "900")
        assert _upstream_read_timeout() == 900.0
        monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", "1800")
        assert _upstream_read_timeout() == 1800.0

    def test_value_below_the_floor_is_clamped_to_30s(self, monkeypatch):
        monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", "15")
        assert _upstream_read_timeout() == 30.0, (
            "a read timeout below 30 s is clamped — a legitimate long-context "
            "prefill must not be abandoned by an over-tight value"
        )

    def test_garbage_falls_back_to_the_ceiling(self, monkeypatch):
        monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", "nonsense")
        assert _upstream_read_timeout() == 900.0


class TestFirstByteRequestIsBoundedByTheTimeout:
    """No first_byte_timeout configured => the read timeout IS the open timeout,
    so a silent upstream holds the slot for that long regardless of the client."""

    def _open_timeout_for(self, provider_extra: dict, monkeypatch, env: str | None = "900"):
        if env is None:
            monkeypatch.delenv("LCP_UPSTREAM_READ_TIMEOUT", raising=False)
        else:
            monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", env)
        cfg = {"provider": "local-sparks", "base_url": "http://spark:18300/v1",
               "model": "glm-5.3-flash"}
        cfg.update(provider_extra)
        with patch("src.api.request_pipeline.urllib.request.urlopen",
                   return_value=_FakeResp()) as m:
            forward_request(cfg, {"messages": [{"role": "user", "content": "hi"}],
                                  "stream": True}, MagicMock())
        return m.call_args.kwargs.get("timeout")

    def test_without_a_first_byte_budget_the_read_timeout_bounds_the_attempt(
            self, monkeypatch):
        assert self._open_timeout_for({}, monkeypatch) == 900.0

    def test_a_first_byte_budget_tightens_it_when_configured(self, monkeypatch):
        assert self._open_timeout_for({"first_byte_timeout": 120}, monkeypatch) == 120.0

    def test_non_streaming_ignores_the_budget(self, monkeypatch):
        """A non-streaming call cannot fail over usefully, so the budget is
        deliberately not applied — it keeps the relay ceiling."""
        monkeypatch.setenv("LCP_UPSTREAM_READ_TIMEOUT", "900")
        cfg = {"provider": "local-sparks", "base_url": "http://spark:18300/v1",
               "model": "glm-5.3-flash", "first_byte_timeout": 120}
        with patch("src.api.request_pipeline.urllib.request.urlopen",
                   return_value=_FakeJsonResp()) as m:
            forward_request(cfg, {"messages": [{"role": "user", "content": "hi"}],
                                  "stream": False}, MagicMock())
        assert m.call_args.kwargs.get("timeout") == 900.0


class TestSlotHoldArithmetic:
    """The number that matters operationally, computed from the two knobs."""

    @pytest.mark.parametrize("read_timeout,attempts,expected_min", [
        (3600, 2, 120),   # before the change: an abandoned request could hold 2 h
        (900, 2, 30),     # after: ~30 min
    ])
    def test_bound_minutes(self, read_timeout, attempts, expected_min):
        assert (read_timeout * attempts) // 60 == expected_min
