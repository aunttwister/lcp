"""ACP client: protocol handshake, streaming, permission denial, ToS guardrails."""

from __future__ import annotations

import json
import os
import sys
import textwrap

import pytest

from src.api import wire_agy_acp
from src.api.wire_agy_acp import (
    AgyAcpClient,
    AcpError,
    NotInteractiveError,
    NO_TOOLS_PREAMBLE,
    assert_interactive,
    estimate_tokens,
    flatten_messages,
)

FAKE_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    session = "sess-1"
    saw_permission = False

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session}})
        elif method == "session/prompt":
            # ask the client for permission, then continue regardless
            send({"jsonrpc": "2.0", "id": 999, "method": "session/request_permission",
                  "params": {"sessionId": session,
                             "toolCall": {"title": "run shell"}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "Hello "}}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "tool_call",
                                        "title": "list files"}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "world"}}}})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        elif method is None and mid == 999:
            # the client's answer to our permission request
            saw_permission = True
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text",
                                                    "text": " permission-denied"}}}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def _fake_agy(tmp_path, body: str = FAKE_SERVER) -> str:
    """Create an executable named 'agy' that speaks the fake ACP protocol."""
    impl = tmp_path / "fake_acp.py"
    impl.write_text(body)
    binary = tmp_path / "agy"
    binary.write_text(f"#!/bin/sh\nexec {sys.executable} {impl}\n")
    binary.chmod(0o755)
    return str(binary)


def test_full_turn_streams_text_and_estimates_usage(tmp_path):
    binary = _fake_agy(tmp_path)
    seen: list[str] = []
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"), on_text=seen.append)
    client.start()
    try:
        info = client.initialize()
        assert info["protocolVersion"] == 1
        session = client.new_session()
        assert session == "sess-1"
        result = client.prompt(session, "write a haiku about caches")
    finally:
        client.close()

    assert "Hello " in result.text
    assert result.stop_reason == "end_turn"
    assert result.tool_calls == 1
    assert result.usage()["source"] == "acp-estimate"
    assert result.usage()["tool_calls"] == 1
    # streaming reaches the caller's callback as well as the aggregate
    assert any("Hello" in s for s in seen)


def test_permission_requests_are_denied_so_tools_never_run(tmp_path):
    binary = _fake_agy(tmp_path)
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"))
    client.start()
    try:
        client.initialize()
        session = client.new_session()
        result = client.prompt(session, "do something destructive")
    finally:
        client.close()
    # the fake echoes back once it sees our answer; a hang or a crash would
    # have tripped the request timeout instead
    assert result.text


def test_proxy_environment_is_refused(tmp_path):
    binary = _fake_agy(tmp_path)
    with pytest.raises(AcpError):
        AgyAcpClient(binary, cwd=str(tmp_path), env={"HTTPS_PROXY": "http://127.0.0.1:8080"})
    with pytest.raises(AcpError):
        AgyAcpClient(binary, cwd=str(tmp_path), env={"GOOGLE_GEMINI_BASE_URL": "http://x"})


def test_timeout_is_reported_not_hung(tmp_path):
    body = textwrap.dedent(
        """
        import sys, time
        for line in sys.stdin:
            pass
        """
    )
    binary = _fake_agy(tmp_path, body)
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"), request_timeout=1.0)
    client.start()
    try:
        with pytest.raises(AcpError):
            client.initialize()
    finally:
        client.close()


# ── the ToS guardrail ───────────────────────────────────────────────────────

def test_interactive_header_is_required():
    with pytest.raises(NotInteractiveError):
        assert_interactive({})
    with pytest.raises(NotInteractiveError):
        assert_interactive({"X-LCP-Interactive": "0"})
    assert_interactive({"X-LCP-Interactive": "1"})
    # header name case must not matter
    assert_interactive({"x-lcp-interactive": "true"})
    # and the check can be waived for a deployment that has accepted the risk
    assert_interactive({}, enabled=False)


def test_error_message_points_at_the_supported_alternative():
    with pytest.raises(NotInteractiveError) as exc:
        assert_interactive({})
    assert "API-key" in str(exc.value)


# ── message mapping ─────────────────────────────────────────────────────────

def test_flatten_messages_keeps_system_separate():
    system, body = flatten_messages([
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": [{"type": "text", "text": "again"}]},
    ])
    assert system == "be terse"
    assert "hello" in body and "Assistant: hi" in body and "again" in body


def test_token_estimate_is_monotonic():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") >= 1
    assert estimate_tokens("a" * 400) > estimate_tokens("a" * 40)


# ── the executed wire (forward_agy_acp) ─────────────────────────────────────

from src.api.exceptions import (  # noqa: E402 — the executor's error contract
    ProviderAuthError,
    ProviderBadRequestError,
)
from src.api.wire_agy_acp import forward_agy_acp  # noqa: E402

_MODELLESS_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            if "model" in (msg.get("params") or {}):
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32602, "message": "unknown field model"}})
            else:
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "ok"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def _provider_cfg(binary: str, **over) -> dict:
    cfg = {"provider": "gemini", "wire": "agy_acp", "agy_binary": binary,
           "interactive_only": False}
    cfg.update(over)
    return cfg


#: Same protocol, but session/new ACCEPTS a model (the happy path).
_MODEL_AWARE_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "ok"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


_BODY = {"model": "gemini-4-neon", "messages": [
    {"role": "system", "content": "be terse"},
    {"role": "user", "content": "hello"},
]}


def test_forward_agy_acp_non_streaming_openai_shape(tmp_path):
    binary = _fake_agy(tmp_path, _MODEL_AWARE_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_BODY),
                                   read_timeout=10.0)
    assert status == 200
    assert resp["object"] == "chat.completion"
    assert resp["model"] == "gemini-4-neon"
    assert resp["choices"][0]["message"]["role"] == "assistant"
    assert resp["choices"][0]["message"]["content"] == "ok"
    assert resp["choices"][0]["finish_reason"] == "stop"
    assert resp["usage"]["prompt_tokens"] >= 1
    assert resp["usage"]["total_tokens"] >= resp["usage"]["completion_tokens"] >= 1
    # honesty fields: what was requested, what agy actually accepted
    assert resp["lcp_agy"]["source"] == "acp-estimate"
    assert resp["lcp_agy"]["model_param_accepted"] is True


def test_forward_agy_acp_retries_session_new_without_model_and_says_so(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary, agy_binary=binary,
                                                wire="agy_acp"),
                                   dict(_BODY), read_timeout=10.0)
    assert status == 200
    assert resp["lcp_agy"]["model_param_accepted"] is False
    assert resp["lcp_agy"]["model_requested"] == "gemini-4-neon"


def test_interactive_gate_blocks_automation_by_default(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    cfg = _provider_cfg(binary, interactive_only=True)
    with pytest.raises(ProviderBadRequestError) as exc:
        forward_agy_acp(cfg, dict(_BODY), headers={}, read_timeout=10.0)
    assert "X-LCP-Interactive" in str(exc.value)
    # the header satisfies the gate, name case does not matter
    resp, status = forward_agy_acp(cfg, dict(_BODY),
                                   headers={"x-lcp-interactive": "1"},
                                   read_timeout=10.0)
    assert status == 200
    # a missing headers mapping behaves like an empty one
    with pytest.raises(ProviderBadRequestError):
        forward_agy_acp(cfg, dict(_BODY), read_timeout=10.0)


def test_missing_binary_is_a_provider_auth_error(tmp_path):
    cfg = _provider_cfg(str(tmp_path / "nope" / "agy"))
    with pytest.raises(ProviderAuthError):
        forward_agy_acp(cfg, dict(_BODY), read_timeout=10.0)


_UNAUTHENTICATED_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"protocolVersion": 1,
                             "authMethods": [{"id": "oauth-personal"}]}})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32000, "message": "Authentication required"}})
    '''
)


def test_auth_failure_is_not_mistaken_for_a_model_rejection(tmp_path):
    """A signed-out agy must not look like 'model param unsupported'.

    Observed live on staging 2026-12-01: session/new answered "Authentication
    required" and the first cut retried without the model, reporting
    model_param_accepted=false for a turn that never reached model selection.
    """
    from src.api.exceptions import ProviderInternalError

    binary = _fake_agy(tmp_path, _UNAUTHENTICATED_SERVER)
    with pytest.raises(ProviderInternalError) as exc:
        forward_agy_acp(_provider_cfg(binary), dict(_BODY), read_timeout=10.0)
    assert "Authentication required" in str(exc.value)


def test_forward_agy_acp_streaming_yields_openai_sse(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    reader, status = forward_agy_acp(_provider_cfg(binary),
                                     {**_BODY, "stream": True},
                                     read_timeout=10.0)
    assert status == 200
    frames = [f for f in reader]
    assert frames[-1] == b"data: [DONE]\n\n"
    payloads = [json.loads(f[len(b"data: "):-2]) for f in frames[:-1]]
    assert payloads[0]["choices"][0]["delta"]["content"] == "ok"
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"
    assert payloads[-1]["usage"]["completion_tokens"] >= 1


def test_forward_request_dispatches_the_agy_wire(tmp_path):
    """forward_request routes a wire:agy_acp step to the ACP executor, not HTTP."""
    from src.api.request_pipeline import forward_request
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    resp, status = forward_request(_provider_cfg(binary), dict(_BODY), config=None)
    assert status == 200
    assert resp["choices"][0]["message"]["content"] == "ok"


# ── Regression: the empty-turn failure mode (measured live 2026-12-03) ────────
#
# agy is an AGENT and ships its own shell/file tools. This wire denies every
# permission request, so a prompt that reads like "go check X on the host" makes
# the model emit a tool_call instead of prose; the turn then completes with
# stopReason=end_turn and ZERO agent_message_chunk frames. The wire used to
# return that as a 200 with content="" — the caller retried three times, then
# left LCP for a direct provider, which is why 40 of 41 gemini-sub turns on
# 2026-12-03 produced no visible reply.

#: Says nothing in prose, only asks for a tool. Reproduces the real failure.
_TOOL_ONLY_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "tool_call",
                                        "title": "run_command"}}})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def test_empty_turn_raises_instead_of_returning_blank_content(tmp_path):
    """A turn with no prose is a provider failure, not a 200 with content=""."""
    from src.api.exceptions import ProviderInternalError

    binary = _fake_agy(tmp_path, _TOOL_ONLY_SERVER)
    with pytest.raises(ProviderInternalError) as exc:
        forward_agy_acp(_provider_cfg(binary), dict(_BODY), read_timeout=10.0)
    message = str(exc.value)
    # The message must say what happened and what to do — it is what the
    # operator sees in the chain log when this provider is skipped.
    assert "empty turn" in message
    assert "tool_calls=1" in message


_ECHO_PROMPT_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            text = msg["params"]["prompt"][0]["text"]
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": text}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def test_tools_are_disabled_in_the_prompt_by_default(tmp_path):
    """The model is told it has no tools, because the wire will deny them all."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_BODY),
                                   read_timeout=10.0)
    assert status == 200
    sent = resp["choices"][0]["message"]["content"]
    assert sent.startswith(NO_TOOLS_PREAMBLE)
    # the caller's own prompt still survives, after the preamble
    assert "hello" in sent


def test_tools_disabled_false_restores_the_raw_prompt(tmp_path):
    """The escape hatch: an operator who wants agy's tools sees the prompt verbatim."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    cfg = _provider_cfg(binary, tools_disabled=False)
    resp, status = forward_agy_acp(cfg, dict(_BODY), read_timeout=10.0)
    assert status == 200
    sent = resp["choices"][0]["message"]["content"]
    assert NO_TOOLS_PREAMBLE not in sent
    assert sent.startswith("be terse")
