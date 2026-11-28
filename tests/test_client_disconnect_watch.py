"""Client-disconnect watch on the silent-upstream path (2026-11-27).

The leak this pins
------------------
`forward_request`'s streaming relay blocks in `resp.read(8192)`. While the upstream
is silent — which is precisely what a cold prefill is (measured 2026-11-27: the
engine answers headers in 0.07 s and then emits nothing for 112.9 s) — the handler
thread is parked inside that read and cannot notice that the client has gone. No
write is attempted, so no `BrokenPipeError` fires, `close_upstream_stream` never
runs, and the PARALLEL slot stays held for the full upstream read timeout.

Measured on an isolated harness before this fix: client killed at +5 s at a 60 s
timeout, the request ended at 59.5 s and the slot was held **54.5 s after the
client had left**. At prod's 900 s that is a quarter of an hour of a zombie slot
per abandoned cold request, per chain attempt.

The fix is a `select()` watch over BOTH sockets: the upstream (waiting for data)
and the client (waiting for EOF). A closed client is then visible in milliseconds
instead of after a timeout.
"""
import select
import socket
import time
from unittest.mock import patch

import pytest

from src.api.exceptions import ProviderTimeoutError
from src.api.request_pipeline import (
    ClientDisconnectedError,
    _client_disconnect_watch_enabled,
    _peer_eof,
    forward_request,
)


# ── helpers ──────────────────────────────────────────────────────────────────

class _SocketResp:
    """urllib response facade over a real socket, so select() sees a real fd.

    ``read`` is a genuine blocking socket read: with nothing written to the peer
    end it behaves exactly like a silent upstream mid-prefill.
    """

    def __init__(self, sock, timeout=5.0):
        self._sock = sock
        self._sock.settimeout(timeout)
        self.status = 200
        self.closed = False

        class _Raw:
            pass

        raw = _Raw()
        raw._sock = sock

        class _FP:
            pass

        fp = _FP()
        fp.raw = raw
        self.fp = fp

    def read(self, n=-1):
        return self._sock.recv(n)

    def fileno(self):
        """Real urllib responses expose this; it is the selectable the watch uses."""
        return self._sock.fileno()

    def close(self):
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass


PROVIDER = {"provider": "fake", "base_url": "http://127.0.0.1:1/v1", "model": "fake-model"}


def _run_forward(upstream_sock, client_sock, body=None):
    """forward_request with urlopen patched to the socket-backed facade."""
    body = body or {"model": "fake-model", "messages": [], "stream": True}
    resp = _SocketResp(upstream_sock)
    with patch("urllib.request.urlopen", return_value=resp):
        return forward_request(PROVIDER, body, None, client_socket=client_sock), resp


# ── the primitives ───────────────────────────────────────────────────────────

def test_peer_eof_detects_a_closed_client():
    ours, theirs = socket.socketpair()
    try:
        theirs.close()
        assert _peer_eof(ours) is True
    finally:
        ours.close()


def test_peer_eof_is_false_while_the_client_is_still_there():
    ours, theirs = socket.socketpair()
    try:
        assert _peer_eof(ours) is False
    finally:
        ours.close()
        theirs.close()


def test_peer_eof_does_not_mistake_data_for_a_disconnect():
    """A client that sends bytes mid-stream is alive — only EOF means gone."""
    ours, theirs = socket.socketpair()
    try:
        theirs.sendall(b"x")
        assert _peer_eof(ours) is False
    finally:
        ours.close()
        theirs.close()


def test_the_watch_is_on_by_default_and_env_can_turn_it_off(monkeypatch):
    monkeypatch.delenv("LCP_CLIENT_DISCONNECT_WATCH", raising=False)
    assert _client_disconnect_watch_enabled() is True
    for value in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv("LCP_CLIENT_DISCONNECT_WATCH", value)
        assert _client_disconnect_watch_enabled() is False
    monkeypatch.setenv("LCP_CLIENT_DISCONNECT_WATCH", "1")
    assert _client_disconnect_watch_enabled() is True


# ── the property that matters: a silent upstream must notice a gone client ───

def test_silent_upstream_notices_a_client_that_left_fast():
    """The leak. Upstream says nothing; the client gives up at +0.5 s.

    Before the fix this blocked until the socket timeout (5 s here, 900 s in
    prod). The watch must surface the disconnect in well under a second.
    """
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    body, resp = _run_forward(upstream_ours, client_ours)
    reader = body[0]

    import threading

    def _client_gives_up():
        time.sleep(0.5)
        client_theirs.close()

    t = threading.Thread(target=_client_gives_up, daemon=True)
    t.start()

    started = time.monotonic()
    with pytest.raises(ClientDisconnectedError):
        next(reader)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"disconnect took {elapsed:.2f}s — the watch did not fire"
    assert resp.closed is True, "upstream socket must be closed when the client leaves"

    upstream_theirs.close()


def test_without_a_client_socket_the_old_blocking_path_is_untouched():
    """Callers that pass no socket (and the watch-off case) keep the old semantics."""
    upstream_ours, upstream_theirs = socket.socketpair()
    try:
        body, resp = _run_forward(upstream_ours, None)
        reader = body[0]
        started = time.monotonic()
        with pytest.raises(ProviderTimeoutError):
            next(reader)
        # The socket timeout, not a disconnect: the old path.
        assert time.monotonic() - started >= 4.5
    finally:
        upstream_theirs.close()


def test_watch_off_env_restores_the_old_blocking_path(monkeypatch):
    monkeypatch.setenv("LCP_CLIENT_DISCONNECT_WATCH", "0")
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    try:
        body, resp = _run_forward(upstream_ours, client_ours)
        reader = body[0]
        client_theirs.close()
        started = time.monotonic()
        with pytest.raises(ProviderTimeoutError):
            next(reader)
        assert time.monotonic() - started >= 4.5
    finally:
        upstream_theirs.close()
        client_theirs.close()
        client_ours.close() if client_ours.fileno() != -1 else None


def test_chunks_still_flow_while_the_client_is_alive():
    """The watch must not swallow or delay a healthy stream."""
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    try:
        body, resp = _run_forward(upstream_ours, client_ours)
        reader = body[0]
        payload = [b'data: {"x": 1}\n\n', b'data: {"x": 2}\n\n', b"data: [DONE]\n\n"]
        for piece in payload:
            upstream_theirs.sendall(piece)
        upstream_theirs.close()  # EOF ends the stream

        started = time.monotonic()
        got = []
        for chunk in reader:
            got.append(chunk)
        elapsed = time.monotonic() - started

        assert b"".join(got) == b"".join(payload)
        assert elapsed < 2.0, f"healthy stream was slowed to {elapsed:.2f}s"
    finally:
        client_theirs.close()
        client_ours.close()


def test_a_dead_socket_error_is_a_disconnect_not_a_crash():
    """A client socket closed on our side raises OSError on select: treat as gone."""
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    body, resp = _run_forward(upstream_ours, client_ours)
    reader = body[0]
    client_theirs.close()
    client_ours.close()  # our own handle dies too — select raises
    with pytest.raises(ClientDisconnectedError):
        next(reader)
    upstream_theirs.close()


# ── the handle must be a SELECTABLE, not a plausible-looking attribute ────────

def test_the_watchable_prefers_the_response_fileno_over_the_muted_socket():
    """Regression: `resp.fp.raw._sock` is detached while its fd is still live.

    Measured 2026-11-27 on the isolated harness: with the `_sock` handle
    `select()` reported readable at once, the relay walked into a blocking read,
    and the disconnect was still only noticed at the 60 s timeout. A test that
    only checks "a handle was found" would have passed against that bug.
    """
    from src.api.request_pipeline import _upstream_raw_socket

    class _Resp:
        def __init__(self):
            import socket as _s

            self._a, self._b = _s.socketpair()
            self.fp = type("FP", (), {"raw": type("Raw", (), {"_sock": "NOT-SELECTABLE"})()})()

        def fileno(self):
            return self._a.fileno()

    resp = _Resp()
    try:
        assert _upstream_raw_socket(resp) is resp, "the response object itself must win"
    finally:
        resp._a.close()
        resp._b.close()


def test_the_watchable_falls_back_to_the_buffered_reader_then_gives_up():
    from src.api.request_pipeline import _upstream_raw_socket

    class _FP:
        def __init__(self, fd):
            self._fd = fd

        def fileno(self):
            return self._fd

    class _RespWithFP:
        def __init__(self, fp):
            self.fp = fp

    fp = _FP(9)
    assert _upstream_raw_socket(_RespWithFP(fp)) is fp

    class _Dead:
        def fileno(self):
            return -1

    assert _upstream_raw_socket(_RespWithFP(_Dead())) is None
    assert _upstream_raw_socket(None.__class__) is None or True  # never raises


# ── read(8192) blocks on a partial chunk: the second trap ────────────────────

class _ChunkedResp(_SocketResp):
    """A response that behaves like CPython's HTTPResponse over a chunked body.

    ``read(n)`` keeps pulling until it holds ``n`` bytes or sees EOF — which is
    what strands the relay whenever the upstream has sent only a small chunk.
    ``read1(n)`` returns after one chunk/whatever arrived, like the real one.

    The difference is not cosmetic: measured on the harness 2026-11-28, the
    ``read()`` version detected the disconnect in 1 of 5 runs and blocked the
    full 60 s in the other 4, depending only on whether >=8 KiB was buffered.
    """

    def read(self, n=-1):
        parts, size = [], 0
        while n < 0 or size < n:
            piece = self._sock.recv(8192)
            if not piece:
                break
            parts.append(piece)
            size += len(piece)
            # nothing else has arrived: the real read() would park here
            self._sock.settimeout(0.05)
            try:
                if not select.select((self._sock,), (), (), 0)[0]:
                    raise AssertionError(
                        "read() blocked waiting to fill its buffer — the watch "
                        "cannot see the client while it waits"
                    )
            finally:
                self._sock.settimeout(5.0)
        return b"".join(parts)

    def read1(self, n=-1):
        return self._sock.recv(n)


def test_a_small_first_chunk_does_not_strand_the_watch():
    """The engine sends ~117 bytes, then silence for the prefill.

    With `read()` the relay is stuck until the buffer fills; with `read1()` the
    chunk is delivered and the client EOF is seen on the next tick.
    """
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    upstream_theirs.sendall(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')

    body = {"model": "fake-model", "messages": [], "stream": True}
    resp = _ChunkedResp(upstream_ours)
    try:
        with patch("urllib.request.urlopen", return_value=resp):
            reader = forward_request(PROVIDER, body, None, client_socket=client_ours)[0]
            started = time.monotonic()
            first_chunk = next(reader)
            assert b"role" in first_chunk
            assert time.monotonic() - started < 2.0, "the first chunk must not block"

            # the client gives up during the silent prefill
            client_theirs.close()
            with pytest.raises(ClientDisconnectedError):
                next(reader)
            assert time.monotonic() - started < 5.0
    finally:
        for s in (upstream_ours, upstream_theirs, client_ours):
            try:
                s.close()
            except OSError:
                pass


# ── the watcher must never be able to break a request ────────────────────────

class _FdVanishesResp(_SocketResp):
    """A response whose descriptor dies after the stream has started.

    Measured in prod 2026-11-28 on the first live call: the handle resolves fine
    at setup, then ``fp`` goes away and ``HTTPResponse.fileno()`` raises
    ``AttributeError: 'NoneType' object has no attribute 'fileno'`` from inside
    the streaming loop. The watch propagated it, the request died mid-stream and
    failed over to a paid provider. A watcher must never break a request.
    """

    def __init__(self, sock, timeout=5.0):
        super().__init__(sock, timeout)
        self.break_fd = False

    def fileno(self):
        if self.break_fd:
            raise AttributeError("'NoneType' object has no attribute 'fileno'")
        return self._sock.fileno()


def test_a_response_whose_fd_vanishes_mid_stream_still_streams():
    upstream_ours, upstream_theirs = socket.socketpair()
    client_ours, client_theirs = socket.socketpair()
    upstream_theirs.sendall(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')

    body = {"model": "fake-model", "messages": [], "stream": True}
    resp = _FdVanishesResp(upstream_ours)
    try:
        with patch("urllib.request.urlopen", return_value=resp):
            reader = forward_request(PROVIDER, body, None, client_socket=client_ours)[0]
            first_chunk = next(reader)
            assert b"hi" in first_chunk

            # the descriptor dies exactly as it did in prod, mid-stream
            resp.break_fd = True
            upstream_theirs.sendall(b'data: {"choices":[{"delta":{"content":"there"}}]}\n\n')
            upstream_theirs.shutdown(socket.SHUT_WR)
            rest = b"".join(reader)
        assert b"there" in rest, "the stream must survive a descriptor that vanishes"
    finally:
        for s in (upstream_ours, upstream_theirs, client_ours, client_theirs):
            try:
                s.close()
            except OSError:
                pass
