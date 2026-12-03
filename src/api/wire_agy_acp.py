"""ACP client for the Antigravity CLI — LCP sits upstream of agy, not in front of Google.

Why ACP and not HTTP. Talking to ``cloudcode-pa.googleapis.com`` with agy's
OAuth client means reproducing Google's client fingerprint, which is precisely
what their terms forbid and what their abuse filter is tuned to catch. The
alternative — the one T3 Code settled on after Google made it delete that code
— is to be an Agent Client Protocol client: spawn the official ``agy`` binary,
let it own the sign-in and the network, and speak JSON-RPC to it over stdio.

What this module therefore never does:

  * read, copy or symlink agy's credential files;
  * set ``HTTPS_PROXY``, ``GOOGLE_GEMINI_BASE_URL`` or any base-URL override;
  * run a tool on the host on agy's behalf — permission requests are denied,
    so agy's native shell/file tools cannot execute.

Usage is measured at the ACP boundary (characters in, characters out, turn and
tool-call counts, wall clock), because Google exposes no subscription token
counters over ACP. Numbers from here are estimates and are labelled as such.

Interactive only. ``assert_interactive`` is the guardrail: consumer Gemini
quota is licensed for a human driving a turn, so the caller must mark a request
as human-initiated (``X-LCP-Interactive: 1``) and automated callers are refused
here rather than quietly breaching the terms.
"""

from __future__ import annotations

import json
import logging
import math
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1

#: Environment keys that would redirect agy away from Google. Refused, not
#: silently ignored: an operator who set one is trying to do the banned thing.
FORBIDDEN_ENV = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "ALL_PROXY",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_CLOUD_BASE_URL",
    "CLOUDCODE_BASE_URL",
)

INTERACTIVE_HEADER = "x-lcp-interactive"

#: Prepended to every ACP prompt. agy is an AGENT: it ships its own native
#: shell/file tools and always offers them to the model. This wire denies every
#: ``session/request_permission`` (see ``AgyAcpClient._dispatch``), so those
#: tools can never run — but the model does not know that and will happily
#: answer "check the disk" by requesting a command instead of writing prose.
#: The turn then ends with ``stopReason: end_turn`` and ZERO message chunks, and
#: the caller receives a 200 carrying an empty ``content``. Measured live
#: 2026-12-03: 40 of 41 gemini-sub turns were empty for exactly this reason.
#:
#: So the prompt states the fact the code already enforces. This is not a policy
#: change — it removes a lie the model was acting on. Operators who genuinely
#: want agy's tools (which this wire does not wire up) can set
#: ``tools_disabled: false`` on the provider row.
NO_TOOLS_PREAMBLE = (
    "You are a plain text-completion backend in this session. You have NO "
    "tools available and no permission to run commands, read files or edit "
    "anything. Do not attempt to call a tool and do not describe tool calls "
    "you are about to make. Answer entirely in prose, from the information "
    "already present in the conversation and your own knowledge. If you "
    "genuinely cannot answer without running something, say so in prose."
)


def tool_relay_preamble(tool_names: Iterable[str]) -> str:
    """The prompt for a turn whose caller offered tools.

    agy cannot be handed the caller's tool schemas over ACP — ``session/prompt``
    takes one string — so it can only ask for tools it already knows: its own
    native ones (``run_command``, ``read_file``, …). Measured 2026-12-03: telling
    it "you cannot run commands, request one of these names instead" made it
    write the request as PROSE ("Please run the terminal tool…") with no
    ``tool_call`` frame at all, which is useless to a caller that executes tool
    calls. Letting it use its own tools produces a real ``tool_call``, and
    ``_relay_tool_calls`` maps that onto the caller's equivalent tool.

    So this preamble explicitly permits the native tools and states the one
    thing that is not true: the call is executed by the host, not by agy.
    """
    names = ", ".join(sorted({str(n) for n in tool_names if str(n).strip()}))
    return (
        "You are the reasoning backend for a host agent. You still have your "
        "usual tools and you should use them normally whenever you need "
        "information or need to act — request the tool with its arguments and "
        "then stop and wait for the result.\n\n"
        "The difference from a normal session: the host agent executes the call "
        "on its own machine and returns the result to you in the next turn, "
        "using these tools where they correspond: "
        f"{names}.\n\n"
        "Do not write a description of a call instead of making it, and never "
        "claim to have run something whose result you have not received. If the "
        "task needs no tool, answer directly in prose."
    )



class AcpError(RuntimeError):
    """Protocol or transport failure talking to agy."""


class NotInteractiveError(AcpError):
    """The caller is not a human-initiated turn, so consumer quota may not be used."""


def assert_interactive(headers: dict, *, enabled: bool = True) -> None:
    """Refuse a request that is not marked human-initiated.

    ``headers`` is the incoming request's header mapping, lower-cased. Automation
    (cron, agent loops, background workers) must route to an API-key provider
    instead; this raises rather than falling back, because a silent fallback
    would spend money the operator did not choose.
    """
    if not enabled:
        return
    value = ""
    for key, val in (headers or {}).items():
        if str(key).lower() == INTERACTIVE_HEADER:
            value = str(val).strip().lower()
            break
    if value in ("1", "true", "yes"):
        return
    raise NotInteractiveError(
        "the Gemini subscription provider serves interactive turns only — "
        "send X-LCP-Interactive: 1 from a human-driven session, or route this "
        "caller to a Gemini API-key provider"
    )


def estimate_tokens(text: str) -> int:
    """Rough token count for reporting. Never presented as a billed figure."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


@dataclass
class TurnResult:
    text: str
    stop_reason: str
    updates: int = 0
    tool_calls: int = 0
    #: The tool calls agy actually requested, in OpenAI ``tool_calls`` shape.
    #: agy is an agent and emits these on ANY tool-shaped prompt; LCP denies the
    #: permission (it must not run vendor tools on this host), so the caller is
    #: the only party that can execute them. Counted in ``tool_calls`` above.
    requested_tool_calls: list = field(default_factory=list)
    duration_seconds: float = 0.0
    input_chars: int = 0
    output_chars: int = 0
    input_tokens_est: int = 0
    output_tokens_est: int = 0
    session_id: str = ""
    raw_stop: str = ""

    def usage(self) -> dict:
        return {
            "input_tokens": self.input_tokens_est,
            "output_tokens": self.output_tokens_est,
            "source": "acp-estimate",
            "input_chars": self.input_chars,
            "output_chars": self.output_chars,
            "turns": 1,
            "tool_calls": self.tool_calls,
            "duration_seconds": round(self.duration_seconds, 3),
        }


class AgyAcpClient:
    """One child ``agy acp`` process, spoken to over newline-delimited JSON-RPC."""

    def __init__(self, binary: str, cwd: str = "/app/data/agy-workspace",
                 request_timeout: float = 300.0,
                 on_text: Optional[Callable[[str], None]] = None,
                 env: Optional[dict] = None):
        self.binary = binary
        self.cwd = cwd
        self.request_timeout = request_timeout
        self.on_text = on_text
        self._env = self._clean_env(env)
        self._proc: Optional[subprocess.Popen] = None
        self._next_id = 0
        self._responses: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self._reader: Optional[threading.Thread] = None
        self._closed = threading.Event()
        self._stderr_tail: list[str] = []

    # ── lifecycle ─────────────────────────────────────────────────────────

    @staticmethod
    def _clean_env(env: Optional[dict] = None) -> dict:
        base = dict(os.environ if env is None else env)
        offending = [k for k in FORBIDDEN_ENV if base.get(k)]
        if offending:
            raise AcpError(
                "refusing to launch agy with " + ", ".join(offending) +
                " set: agy must reach Google directly, under its own sign-in"
            )
        base.pop("PYTHONPATH", None)
        return base

    def start(self) -> None:
        os.makedirs(self.cwd, exist_ok=True)
        self._proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
            [self.binary, "acp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=self._env,
            text=True,
            bufsize=1,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def close(self) -> None:
        self._closed.set()
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 — closing a dead pipe is not an error
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def __enter__(self) -> "AgyAcpClient":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── transport ─────────────────────────────────────────────────────────

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                self._stderr_tail = (self._stderr_tail + [line])[-20:]
                logger.debug("agy_stderr", extra={"line": line})

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("agy_non_json", extra={"line": line[:200]})
                continue
            self._dispatch(msg)
        self._closed.set()

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            waiter = self._responses.pop(int(msg["id"]), None)
            if waiter is not None:
                waiter.put(msg)
            return
        method = msg.get("method") or ""
        if method == "session/update":
            self._handle_update(msg.get("params") or {})
            return
        if method == "session/request_permission":
            # LCP has no approval UI and must not become one: denying keeps
            # agy's shell/file tools from ever running on this host.
            self._send({"jsonrpc": "2.0", "id": msg.get("id"),
                        "result": {"outcome": {"outcome": "cancelled"}}})
            return
        if "id" in msg:
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601, "message": f"unsupported method {method}"}})

    def _handle_update(self, params: dict) -> None:
        update = params.get("update") or {}
        kind = update.get("sessionUpdate") or ""
        if kind in ("agent_message_chunk", "agent_message"):
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else ""
            if text and self.on_text:
                self.on_text(text)
        elif kind in ("tool_call", "tool_call_update"):
            # agy asked to run one of ITS OWN tools (run_command, read_file, …).
            # The permission is denied, so nothing runs here — but the REQUEST is
            # the whole point on an agent turn: capture it so the caller can
            # execute the same operation itself and feed the result back. Losing
            # it left the caller with an empty 200 (40/41 turns on 2026-12-03)
            # because agy had nothing to say once its tool was cancelled.
            self._capture_tool_call(update)

    def _send(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpError("agy acp process is not running")
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()

    def _capture_tool_call(self, update: dict) -> None:
        """Record one requested tool call, in OpenAI ``tool_calls`` shape.

        Deduplicated by ``toolCallId``: ACP emits ``tool_call`` and then several
        ``tool_call_update`` frames for the SAME call, so counting frames inflates
        the number (4 frames for one command, measured 2026-12-03) and the caller
        would execute the operation repeatedly.

        The last frame for an id wins, because that is the most complete one:
        arg streams arrive incrementally (``rawInput`` fills in over updates).
        Names are used verbatim and the arguments are JSON-encoded, matching the
        OpenAI contract ``{"name", "arguments"}`` the callers already parse.
        """
        call_id = str(update.get("toolCallId") or "").strip()
        name = str(update.get("name") or update.get("title") or "").strip()
        if not name:
            return
        if not call_id:
            # A frame with no id cannot be keyed for dedupe, but dropping it
            # would lose a call the model really asked for (and the caller
            # would see an empty turn). Synthesise a stable id from the
            # position instead, so this call is still relayed exactly once.
            call_id = f"agy_call_{len(getattr(self, '_requested_tool_calls', None) or {})}"
        args = update.get("args")
        if args is None:
            args = update.get("rawInput")
        if args is None:
            args = {}
        try:
            arguments = json.dumps(args) if not isinstance(args, str) else args
        except (TypeError, ValueError):
            arguments = json.dumps({"_unserialisable": str(args)[:400]})
        requested = getattr(self, "_requested_tool_calls", None)
        if requested is None:
            requested = self._requested_tool_calls = {}
        requested[call_id] = {"id": call_id, "name": name, "arguments": arguments,
                              "kind": update.get("kind") or ""}
        self._tool_calls = len(requested)

    def requested_tool_calls(self) -> list[dict]:
        """Captured tool calls in the order first seen, OpenAI ``tool_calls``-ish."""
        return list((getattr(self, "_requested_tool_calls", None) or {}).values())

    def request(self, method: str, params: dict, timeout: Optional[float] = None) -> dict:
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
        waiter: queue.Queue = queue.Queue()
        self._responses[req_id] = waiter
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            msg = waiter.get(timeout=timeout or self.request_timeout)
        except queue.Empty as exc:
            self._responses.pop(req_id, None)
            raise AcpError(
                f"agy did not answer {method} within {timeout or self.request_timeout}s"
                + (f"; stderr: {self._stderr_tail[-3:]}" if self._stderr_tail else "")
            ) from exc
        if "error" in msg:
            err = msg["error"] or {}
            raise AcpError(f"{method} failed: {err.get('message') or err}")
        return msg.get("result") or {}

    # ── protocol ──────────────────────────────────────────────────────────

    def initialize(self) -> dict:
        return self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False},
        })

    def new_session(self, cwd: Optional[str] = None, mcp_servers: Optional[list] = None,
                    model: Optional[str] = None) -> str:
        result = self.request("session/new", {
            "cwd": cwd or self.cwd,
            "mcpServers": mcp_servers or [],
            # Sent only when the caller names a model. An ACP revision that
            # does not know the field is handled by the caller's retry without
            # it — never by stripping it silently from a retry that claims the
            # requested model was honoured.
            **({"model": model} if model else {}),
        })
        session_id = result.get("sessionId") or result.get("session_id") or ""
        if not session_id:
            raise AcpError("session/new returned no sessionId")
        return session_id

    def prompt(self, session_id: str, text: str, timeout: Optional[float] = None) -> TurnResult:
        started = time.monotonic()
        chunks: list[str] = []
        caller_cb = self.on_text
        # Per-turn reset. The client lives for the whole session in some callers,
        # so a stale list here would replay the PREVIOUS turn's tool calls and the
        # caller would execute an operation the model no longer wants.
        self._requested_tool_calls = {}
        self._tool_calls = 0

        def collect(piece: str) -> None:
            chunks.append(piece)
            if caller_cb:
                caller_cb(piece)

        previous, self.on_text = self.on_text, collect
        try:
            result = self.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
            }, timeout=timeout)
        finally:
            self.on_text = previous

        body = "".join(chunks)
        elapsed = time.monotonic() - started
        return TurnResult(
            text=body,
            stop_reason=result.get("stopReason") or result.get("stop_reason") or "end_turn",
            raw_stop=str(result.get("stopReason") or ""),
            tool_calls=len(self._requested_tool_calls),
            requested_tool_calls=self.requested_tool_calls(),
            duration_seconds=elapsed,
            input_chars=len(text),
            output_chars=len(body),
            input_tokens_est=estimate_tokens(text),
            output_tokens_est=estimate_tokens(body),
            session_id=session_id,
        )


def flatten_messages(messages: Iterable[dict]) -> tuple[str, str]:
    """Split OpenAI chat messages into (system_text, prompt_text) for ACP.

    ACP takes one prompt string; system content is kept separate so the caller
    can decide whether to prepend it or pass it as session context.
    """
    system_parts: list[str] = []
    body: list[str] = []
    for msg in messages or []:
        role = (msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if isinstance(content, list):
            text = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        else:
            text = str(content or "")
        if role == "system":
            system_parts.append(text)
        elif role == "assistant":
            body.append(f"Assistant: {text}")
        elif role == "tool":
            body.append(f"Tool result: {text}")
        else:
            body.append(text)
    return "\n\n".join(p for p in system_parts if p), "\n\n".join(p for p in body if p)


# ── The executed wire ────────────────────────────────────────────────────────
#
# ``_select_wire_format`` in request_pipeline can RESOLVE the agy_acp wire; the
# executor below is what RUNS it. Without this half the wire was a recognised
# name with no call sites — forward_request would have gone on to build an HTTP
# URL from the provider's deliberately-empty ``api_base`` and failed.

#: agy stop reasons → OpenAI finish_reason. Unknown reasons map to ``stop``:
#: the mapping must never invent ``length``/``content_filter`` the ACP turn
#: did not report.
_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "max_token_requests": "length",
    "refusal": "content_filter",
}


def _agy_response_envelope(provider_cfg: dict, model: str) -> tuple[str, str]:
    """(id, model) for the OpenAI-shaped response this wire synthesises."""
    import time as _time

    turn_model = model or provider_cfg.get("model") or "agy-default"
    return f"chatcmpl-agy-{int(_time.time())}-{os.getpid()}", turn_model


#: agy's native tool name → the capability it represents. agy is an agent with
#: its OWN tools (``run_command``, ``read_file``, …); the caller has its own,
#: differently named tools (``terminal``, ``view_file``, …). Forwarding agy's
#: names verbatim would hand the caller a tool it cannot execute — a failure
#: dressed up as a success — so names are mapped to a capability first and then
#: to the caller's tool that provides it, with the arguments rebuilt from the
#: caller's own parameter schema.
_AGY_TOOL_CAPABILITY = {
    "run_command": "execute",
    "manage_task": "processes",
    "read_file": "read_file",
    "write_file": "write_file",
    "edit_file": "edit_file",
    "search_web": "web_search",
    "ask_question": "ask_user",
    "update_steps": "plan",
    "invoke_subagent": "subagent",
    "send_message": "message",
}

#: Capability → names callers commonly give the tool that provides it, most
#: specific first. Used only to RANK a match; the caller's schema always decides
#: the final name and argument shape.
_CAPABILITY_TOOL_HINTS = {
    "execute": ("run_command", "terminal", "shell", "bash", "exec", "execute", "run"),
    "read_file": ("read_file", "read", "view_file", "cat", "open_file"),
    "write_file": ("write_file", "create_file", "write", "save_file"),
    "edit_file": ("edit_file", "patch", "str_replace", "apply_patch", "edit"),
    "web_search": ("web_search", "search_web", "search", "browse"),
    "processes": ("manage_task", "process", "processes"),
    "ask_user": ("ask_user", "clarify", "question"),
    "plan": ("update_steps", "todo", "plan"),
    "message": ("send_message", "message"),
    "subagent": ("invoke_subagent", "delegate", "subagent", "task"),
}

#: agy argument key → semantic slot. agy's own keys are CamelCase and carry
#: agent-only noise (``WaitMsBeforeAsync``, ``toolSummary``); the caller's
#: schema wants its own names, so arguments are re-keyed by meaning and then
#: filtered through that schema.
_AGY_ARG_SLOTS = {
    "commandline": "command", "command": "command", "cmd": "command",
    "script": "command", "shell_command": "command",
    "path": "path", "file_path": "path", "filepath": "path",
    "absolute_path": "path", "abspath": "path", "target_file": "path",
    "content": "content", "text": "content", "data": "content",
    "file_text": "content", "new_content": "content",
    "old_string": "old_string", "old_text": "old_string",
    "target": "old_string", "search": "old_string", "find": "old_string",
    "new_string": "new_string", "new_text": "new_string",
    "replacement": "new_string", "replace": "new_string",
    "query": "query", "q": "query", "search_query": "query",
    "url": "url",
}


def _caller_tool_specs(tools: Iterable[dict] | None) -> list[dict]:
    """Normalise the caller's tool list to ``[{name, description, parameters}]``.

    Accepts both OpenAI shapes — ``{"type": "function", "function": {...}}`` and
    the legacy flat ``{"name", "parameters"}`` — because a caller that sends the
    legacy shape otherwise looks like it offered no tools at all.
    """
    specs: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        specs.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": params if isinstance(params, dict) else {},
        })
    return specs


def _match_caller_tool(agy_name: str, specs: list[dict]) -> dict | None:
    """The caller tool that provides ``agy_name``'s capability, or ``None``."""
    if not specs:
        return None
    lowered = agy_name.strip().lower()
    for spec in specs:  # exact name first: the caller may well use agy's name
        if spec["name"].lower() == lowered:
            return spec
    capability = _AGY_TOOL_CAPABILITY.get(lowered)
    if not capability:
        return None
    hints = _CAPABILITY_TOOL_HINTS.get(capability, ())
    for hint in hints:
        for spec in specs:
            if spec["name"].lower() == hint:
                return spec
    for hint in hints:  # substring, last resort
        for spec in specs:
            if hint in spec["name"].lower():
                return spec
    return None


def _agy_slots(arguments) -> dict:
    """Re-key agy's arguments onto semantic slots (dropping agent-only noise)."""
    try:
        raw = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    slots: dict = {}
    for key, value in raw.items():
        slot = _AGY_ARG_SLOTS.get(str(key).strip().lower())
        if slot and slot not in slots:
            slots[slot] = value
    return slots


def _adapt_arguments(slots: dict, spec: dict) -> str:
    """Build the argument JSON the caller's OWN schema expects.

    Property names come from that schema; values come from the semantic slots.
    A slot the schema does not name is dropped rather than smuggled through, so
    a caller never receives a parameter it did not declare.
    """
    parameters = spec.get("parameters")
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    if not isinstance(properties, dict) or not properties:
        # No schema to adapt to — pass the semantic slots through unchanged.
        return json.dumps(slots)
    out: dict = {}
    for prop in properties:
        low = str(prop).strip().lower()
        if low in slots:
            out[prop] = slots[low]
            continue
        for key, value in slots.items():
            if key == low or key in low or low in key:
                out[prop] = value
                break
    if not out:
        out = dict(slots)
    return json.dumps(out)


def _relay_tool_calls(requested: Iterable[dict], specs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Translate agy's requested tool calls into the caller's ``tool_calls``.

    Returns ``(relayed, unmatched)``. ``unmatched`` holds the calls the caller
    has no tool for — those must NOT be invented, because handing a caller a
    tool it never offered is a silent failure the harness cannot recover from.
    """
    relayed: list[dict] = []
    unmatched: list[dict] = []
    for call in requested or []:
        spec = _match_caller_tool(str(call.get("name") or ""), specs)
        if spec is None:
            unmatched.append(call)
            continue
        relayed.append({
            "id": call.get("id") or f"call_{len(relayed)}",
            "type": "function",
            "function": {
                "name": spec["name"],
                "arguments": _adapt_arguments(_agy_slots(call.get("arguments")), spec),
            },
        })
    return relayed, unmatched


def _agy_openai_body(provider_cfg: dict, body: dict, headers: dict | None,
                     read_timeout: float) -> tuple[dict, "TurnResult", bool]:
    """Run ONE turn through the official agy binary over ACP.

    Returns ``(openai_response_dict, turn, model_param_accepted)``. Raises the
    provider error classes the chain understands, so an agy failure fails over
    like any other provider instead of surfacing as a generic gateway 500.
    """
    from .exceptions import (
        ProviderAuthError,
        ProviderBadRequestError,
        ProviderInternalError,
        ProviderTimeoutError,
    )
    from .tools import agy_cli

    provider_name = provider_cfg.get("provider") or "gemini"

    # ── the ToS gate ──────────────────────────────────────────────────────
    # Per-provider, operator-owned. The preset ships ``interactive_only: True``
    # (the conservative Nov 29 posture). The 2026-12-01 terms update explicitly
    # allows calling the unmodified harness as a tool/subagent from another
    # harness, so an operator may set ``interactive_only: false`` to serve
    # automated harness traffic — that is a recorded operator decision, not a
    # default. Everything that makes the use allowed is unchanged: the binary
    # is unmodified, it owns the sign-in, and no credential ever leaves it.
    interactive_only = provider_cfg.get("interactive_only", True)
    try:
        assert_interactive(headers or {}, enabled=bool(interactive_only))
    except NotInteractiveError as exc:
        raise ProviderBadRequestError(
            f"Provider {provider_name}: {exc}"
        ) from exc

    # Per-provider identity: each Gemini subscription provider runs its own agy
    # copy against its own credential HOME (agy_identity). A provider that
    # names no identity keeps the v1 shared binary + shared sign-in.
    provider_identity = provider_cfg.get("provider") or ""
    binary = provider_cfg.get("agy_binary") or str(agy_cli.binary_path())
    if provider_identity and provider_cfg.get("identity_scoped", True):
        try:
            from .tools import agy_identity
            _idst = agy_identity.status_for(provider_identity)
            if _idst.get("installed"):
                binary = _idst["path"]
        except Exception:  # noqa: BLE001 — fall back to the shared binary
            pass
    if not os.path.exists(binary):
        raise ProviderAuthError(
            f"Provider {provider_name}: the agy binary is not installed at "
            f"{binary}. Enable the Gemini vendor plugin in Settings "
            f"(POST /api/settings/plugins {{name: 'gemini', enabled: true}}), "
            f"then sign in once inside the container."
        )

    system_text, prompt_text = flatten_messages(body.get("messages") or [])
    full_prompt = "\n\n".join(p for p in (system_text, prompt_text) if p)
    if not full_prompt.strip():
        raise ProviderBadRequestError(
            f"Provider {provider_name}: the request carries no text content "
            f"the ACP wire can send (image-only prompts are not supported here)."
        )

    # The caller's tool schemas. agy cannot SEE these (ACP takes one prompt
    # string and agy runs its own tool loop), so they are used to translate the
    # tool calls agy asks for back into tools THIS caller can execute.
    caller_tools = _caller_tool_specs(body.get("tools") or body.get("functions"))
    tool_names = [spec["name"] for spec in caller_tools]

    # Tell the model the truth about its tools. There are only two truths, and
    # picking the wrong one is what produced the empty turns:
    #
    #   * the caller offered tools → agy cannot run them itself (its native
    #     tools are denied), but the CALLER can. So it is told to ask for one of
    #     those tools and stop; the request is relayed and executed host-side.
    #   * the caller offered none  → it has nothing to ask for, so it answers in
    #     prose (the original fix for prompt-triggered tool loops).
    #
    # ``tools_disabled: true`` forces the prose mode even when the caller offers
    # tools — the operator's escape hatch to a pure text backend.
    tools_disabled = bool(provider_cfg.get("tools_disabled", False))
    if tools_disabled or not tool_names:
        full_prompt = f"{NO_TOOLS_PREAMBLE}\n\n{full_prompt}"
    else:
        full_prompt = f"{tool_relay_preamble(tool_names)}\n\n{full_prompt}"

    wire_model = body.get("model") or provider_cfg.get("model") or ""
    if provider_identity and provider_cfg.get("identity_scoped", True):
        from .tools import agy_identity
        env = agy_identity.child_env_for(provider_identity)
    else:
        env = agy_cli.child_env()
    model_param_accepted = True
    try:
        with AgyAcpClient(binary=binary, request_timeout=read_timeout,
                          env=env) as client:
            client.initialize()
            try:
                session_id = client.new_session(model=wire_model or None)
            except AcpError as exc:
                # Only a PARAMETER-shaped rejection justifies the retry: agy's
                # ACP revision may not know a ``model`` field. An auth failure
                # or a crashed binary must propagate unchanged — retrying those
                # without the field would run a second doomed session and then
                # report ``model_param_accepted: false`` for a turn that never
                # got as far as model selection (observed live 2026-12-01,
                # unsigned-in staging: "Authentication required").
                msg = str(exc).lower()
                parameter_shaped = any(
                    marker in msg
                    for marker in ("unknown field", "unexpected field",
                                   "unknown parameter", "invalid param",
                                   "unsupported field", "invalid argument")
                )
                if not wire_model or not parameter_shaped:
                    raise
                # Retry WITHOUT the model rather than failing the turn: the
                # response then records honestly that the requested model was
                # not sent.
                model_param_accepted = False
                logger.warning("agy_session_new_model_rejected", extra={
                    "provider": provider_name, "model": wire_model,
                })
                session_id = client.new_session()
            turn = client.prompt(session_id, full_prompt, timeout=read_timeout)
    except NotInteractiveError:
        raise
    except TimeoutError as exc:  # ACP request timeout surfaces as queue.Empty → AcpError
        raise ProviderTimeoutError(
            f"Provider {provider_name}: agy turn timed out after {read_timeout:.0f}s"
        ) from exc
    except AcpError as exc:
        # Not signed in, binary crashed, protocol mismatch: a provider-side
        # fault the breaker should count and the chain should route around.
        raise ProviderInternalError(
            f"Provider {provider_name}: agy ACP failure: {exc}"
        ) from exc
    except Exception as exc:
        raise ProviderInternalError(
            f"Provider {provider_name}: agy turn failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    finish = _FINISH_REASONS.get((turn.stop_reason or "").strip(), "stop")
    resp_id, resp_model = _agy_response_envelope(provider_cfg, wire_model)
    detail = turn.usage()
    detail["model_requested"] = wire_model
    detail["model_param_accepted"] = model_param_accepted
    detail["interactive_only"] = bool(interactive_only)

    # Translate the tool calls agy asked for into tools THIS caller offered.
    relayed, unmatched = _relay_tool_calls(turn.requested_tool_calls, caller_tools)
    detail["tool_calls_requested"] = len(turn.requested_tool_calls or [])
    detail["tool_calls_relayed"] = [c["function"]["name"] for c in relayed]
    if unmatched:
        # Not fatal on its own: the caller may still get prose. But it is
        # recorded, because a silently dropped request is why the turn looks
        # empty when it was really "I need a tool you do not have".
        detail["tool_calls_unmatched"] = [c.get("name") for c in unmatched]
        logger.info("agy_tool_calls_unmatched", extra={
            "provider": provider_name,
            "requested": [c.get("name") for c in turn.requested_tool_calls or []],
            "offered": tool_names,
        })

    if relayed:
        # A tool-call turn legitimately carries no prose: the caller executes
        # the call and sends the result back. ``finish_reason`` must say
        # ``tool_calls`` or the caller treats the missing content as a failure.
        finish = "tool_calls"
        message = {
            "role": "assistant",
            "content": turn.text or None,
            "tool_calls": relayed,
        }
    elif not (turn.text or "").strip():
        # An empty turn is a FAILURE, not a success. Nothing to say AND nothing
        # to run means the turn produced nothing at all. Returning it as a 200
        # with an empty ``content`` made the caller retry three times and then
        # leave LCP entirely for a direct provider — the fallback the operator
        # sees in Slack, and the one that never reaches this database. Raising
        # here means the chain fails over inside LCP instead, where it is
        # counted, logged and visible.
        unmatched_hint = (
            f" It requested {[c.get('name') for c in unmatched]}, which this "
            f"caller does not offer (it offers {tool_names})."
            if unmatched else ""
        )
        raise ProviderInternalError(
            f"Provider {provider_name}: agy returned an empty turn "
            f"(stop={turn.stop_reason!r}, tool_calls={turn.tool_calls}). "
            f"The model requested a tool that could not be relayed."
            f"{unmatched_hint}"
        )
    else:
        message = {"role": "assistant", "content": turn.text}
    resp = {
        "id": resp_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": resp_model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish,
        }],
        # Estimated at the ACP boundary — Google exposes no subscription token
        # counters. Labelled by ``source`` in ``lcp_agy``; never a billed figure.
        "usage": {
            "prompt_tokens": turn.input_tokens_est,
            "completion_tokens": turn.output_tokens_est,
            "total_tokens": turn.input_tokens_est + turn.output_tokens_est,
        },
        "lcp_agy": detail,
    }
    return resp, turn, model_param_accepted


def forward_agy_acp(provider_cfg: dict, body: dict, headers: dict | None = None,
                    read_timeout: float = 300.0):
    """Execute the agy_acp wire. Same return contract as ``forward_request``.

    Non-streaming returns ``(response_body_dict, 200)``; streaming returns
    ``(chunk_iterable_of_bytes, 200)`` — a synthesized single-content SSE
    sequence, because the full ACP turn is already collected by the time this
    assembles its frames.
    """
    import json as _json
    import time as _time

    resp, turn, _accepted = _agy_openai_body(provider_cfg, body, headers, read_timeout)
    if not body.get("stream"):
        return resp, 200

    resp_id = resp["id"]
    model = resp["model"]
    finish = resp["choices"][0]["finish_reason"]

    def _frames():
        choice = resp["choices"][0]
        message = choice["message"]
        if message.get("tool_calls"):
            # OpenAI streams tool calls as deltas with an index per call. A
            # single concatenated content chunk (what this wire did before)
            # loses them entirely, so a streaming caller sees an empty turn.
            index = 0
            for call in message["tool_calls"]:
                tool_delta: dict = {"tool_calls": [{
                    "index": index,
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["function"]["name"],
                                 "arguments": call["function"]["arguments"]},
                }]}
                if index == 0:
                    tool_delta["role"] = "assistant"
                yield f"data: {_json.dumps({'id': resp_id, 'object': 'chat.completion.chunk', 'created': int(_time.time()), 'model': model, 'choices': [{'index': 0, 'delta': tool_delta, 'finish_reason': None}]})}\n\n".encode("utf-8")
                index += 1
        else:
            chunk = {
                "id": resp_id, "object": "chat.completion.chunk",
                "created": int(_time.time()), "model": model,
                "choices": [{"index": 0,
                             "delta": {"role": "assistant", "content": turn.text},
                             "finish_reason": None}],
            }
            yield f"data: {_json.dumps(chunk)}\n\n".encode("utf-8")
        final = {
            "id": resp_id, "object": "chat.completion.chunk",
            "created": int(_time.time()), "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            "usage": resp["usage"],
        }
        yield f"data: {_json.dumps(final)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"

    return _frames(), 200
