"""In-flight request registry.

The ``requests`` table records a request only when it FINISHES: ``record_cost()``
writes the row — and its ``latency_ms`` — after the reply has already left. A
call that is still running therefore has **no row anywhere**, which makes the DB
useless for the one question an operator watching a busy box actually asks:
*what is being worked on right now?*

This module keeps the live set in memory instead. The server is a single
``ThreadingHTTPServer`` process (see ``server.py``), so an in-process registry is
the whole state; ``_LOCK`` is what makes it safe across the handler threads.

Deliberately **not** persisted. An in-flight entry is only true while the process
that owns it is alive, and a restart ends every request it was tracking — a
surviving row would be a ghost claiming work that no longer exists. For the same
reason ``sweep()`` drops entries older than ``MAX_AGE_S``: a thread that dies
between ``begin()`` and ``end()`` must not leave a permanent phantom on the page.

Nothing here may raise into a request path. Every public function is total —
the registry is an observation aid, and an observation aid that can fail a
request is worse than no aid at all.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

#: Entries older than this are dropped by ``sweep()``. Chosen well above the
#: longest realistic call (LCP's own upstream read timeout ceiling is 900 s) so
#: it can never cut short a genuinely-running request, while still bounding a
#: leak to hours rather than forever.
MAX_AGE_S = 6 * 3600

_LOCK = threading.Lock()
_ENTRIES: dict[str, dict] = {}


def begin(profile: str, model: str, provider: str, *,
          prompt_tokens: int = 0,
          stream: bool = False,
          conversation_id: str | None = None,
          tools: int = 0) -> str:
    """Register a request as started. Returns a token for :func:`end`.

    ``provider`` is the provider the request is *first sent to* — for a chain,
    the primary step. That is the only fact the caller knows at ``begin()`` time;
    once the chain engages, :func:`update` moves the entry to the step that is
    actually on the wire (CUR-329), so the page shows what is being tried now
    rather than what was tried first. The finished row in ``requests`` remains
    the authoritative record of who finally answered.
    """
    token = uuid.uuid4().hex
    entry = {
        "id": token,
        "profile": profile or "unknown",
        "model": model or "unknown",
        "provider": provider or "unknown",
        "started_at": time.time(),
        "prompt_tokens": int(prompt_tokens or 0),
        "stream": bool(stream),
        "conversation_id": conversation_id,
        "tools": int(tools or 0),
    }
    with _LOCK:
        _ENTRIES[token] = entry
    return token


def end(token: str | None) -> None:
    """Deregister a request. Safe to call with ``None`` or an unknown token."""
    if not token:
        return
    with _LOCK:
        _ENTRIES.pop(token, None)


def update(token: str | None, *, provider: str | None = None,
           model: str | None = None) -> None:
    """Move a live entry to the chain step currently on the wire (CUR-329).

    A chain registers its PRIMARY step at ``begin()``; when fallback engages the
    entry would otherwise keep claiming the primary for the whole call — the page
    showed "local-sparks" while the bill was accruing on "deepseek". The handler
    passes an ``on_step`` callback into ``try_chain`` and this is what it calls
    before each wire attempt.

    Total, like every public function here: an unknown or ``None`` token, or
    fields that arrive empty, are a no-op — a registry that could raise into the
    chain would be fixing the label at the cost of the request it labels.
    """
    if not token:
        return
    with _LOCK:
        entry = _ENTRIES.get(token)
        if entry is None:
            return
        if provider:
            entry["provider"] = str(provider)
        if model:
            entry["model"] = str(model)


def sweep(max_age_s: int = MAX_AGE_S) -> int:
    """Drop entries older than ``max_age_s``. Returns how many were dropped."""
    cutoff = time.time() - max_age_s
    with _LOCK:
        stale = [k for k, v in _ENTRIES.items() if v["started_at"] < cutoff]
        for k in stale:
            del _ENTRIES[k]
    return len(stale)


def snapshot() -> list[dict]:
    """Every in-flight request, longest-running first.

    ``elapsed_s`` is computed here rather than stored, so the caller always gets
    a value consistent with the moment of the call.
    """
    now = time.time()
    with _LOCK:
        rows = []
        for v in _ENTRIES.values():
            row = dict(v)
            row["elapsed_s"] = round(now - v["started_at"], 1)
            rows.append(row)
    rows.sort(key=lambda r: r["elapsed_s"], reverse=True)
    return rows


def clear() -> None:
    """Empty the registry. For tests — never called from the request path."""
    with _LOCK:
        _ENTRIES.clear()


def count() -> int:
    """Number of in-flight requests, without building the snapshot."""
    with _LOCK:
        return len(_ENTRIES)


# ── Admission control (2026-11-26 retry storm) ──────────────────────────────
# During the storm every client reconnect became ANOTHER queued stream: the
# queue grew to 10, and cold 249k-token prefills meant every entry needed
# minutes before its first byte — far past the client's patience. Failing a new
# stream FAST (503 + Retry-After) instead of forwarding it into a lost race is
# what breaks that loop: the client gets a decision immediately and retries on
# its own schedule instead of feeding the queue.
#
# MEASURED 2026-11-26 (A/B: shipped vs pre-fix image, same engine, same DB) —
# this guard is the one with a real differential, and the companion
# cancel-on-disconnect change is NOT.
#   * 5th concurrent stream on a capped profile: 503 in 0.00 s + Retry-After
#     with the guard, 200 without it.
#   * requests_waiting with 4 live streams: 0 with, 1 without.
#   * Engine release after a mid-stream client abort: 10.1 s on BOTH images —
#     the pre-fix path already closed the upstream (failed write -> handler
#     thread dies -> generator finalized by refcount -> finally: resp.close()).
#     So cancel-on-disconnect is hardening, not the fix.
#   * What the disconnect change does NOT cover, and neither does this one: a
#     request whose upstream never produces a first byte. Nothing is written, so
#     no write error can fire; the slot is held until the upstream read timeout
#     (LCP_UPSTREAM_READ_TIMEOUT) x chain attempts. See
#     tests/test_upstream_timeout_bound.py.
#: Cap of concurrent STREAMING requests per profile. 0 disables the guard.
_STREAM_LIMIT_ENV = "LCP_MAX_STREAMS_PER_PROFILE"
_STREAM_LIMIT_DEFAULT = 4


def stream_limit() -> int:
    """Concurrent-stream cap per profile (env ``LCP_MAX_STREAMS_PER_PROFILE``).

    0 disables admission control. Total — a bad env value falls back to the
    default rather than failing the request path that consults it.
    """
    raw = os.environ.get(_STREAM_LIMIT_ENV, "")
    try:
        value = int(raw) if raw else _STREAM_LIMIT_DEFAULT
    except (TypeError, ValueError):
        value = _STREAM_LIMIT_DEFAULT
    return max(value, 0)


def streams_active(profile: str) -> int:
    """Number of streaming requests currently in flight for ``profile``.

    The CALLER-side count: one profile's blast radius. Distinct from
    :func:`streams_active_for_provider`, which counts what the upstream is serving —
    fairness versus capacity. Both are needed; neither implies the other.
    """
    key = profile or "unknown"
    with _LOCK:
        return sum(1 for v in _ENTRIES.values()
                   if v.get("stream") and (v.get("profile") or "unknown") == key)


def streams_active_for_provider(provider: str, exclude: str | None = None) -> int:
    """Number of streaming requests currently on the wire against ``provider``.

    Counted across EVERY profile, because capacity is a property of the provider and not
    of the caller: several profiles may share one upstream, and the provider only sees the
    total. An entry counts under the provider it is CURRENTLY on — ``update()`` moves it
    as a chain advances (CUR-329) — so this matches what the provider is actually serving,
    not which profile asked first.

    ``exclude`` drops one token: the handler registers a request as in-flight BEFORE the
    chain runs, so the request being admitted is already in the registry. Without excluding
    it the request counts ITSELF against the ceiling, and a provider capped at 2 admits only
    one — measured 2026-11-26 (cap 2, one stream live, the second answered 503 while the
    gate logged ``on_wire: 2``). The entry is only genuinely "on the wire" once a step
    passes every gate, so the caller's own entry must not be counted against itself.
    """
    key = provider or "unknown"
    with _LOCK:
        return sum(1 for tok, v in _ENTRIES.items()
                   if tok != exclude
                   and v.get("stream") and (v.get("provider") or "unknown") == key)

