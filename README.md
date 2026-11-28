# simple-lcp

**A self-hosted control plane for LLM harnesses.** One container, one port, SQLite — no cloud
dependency, no Postgres, no Redis.

[![License](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![CI](https://github.com/aunttwister/simple-lcp/actions/workflows/ci.yml/badge.svg)](https://github.com/aunttwister/simple-lcp/actions/workflows/ci.yml)

---

## Contents

- [What it is](#what-it-is)
- [The profile is the unit of configuration](#the-profile-is-the-unit-of-configuration)
- [Pages](#pages)
- [How a request is handled](#how-a-request-is-handled)
- [Routing](#routing)
- [Model capabilities](#model-capabilities)
- [Optional modules](#optional-modules)
- [Clients](#clients)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Tests](#tests)
- [Status](#status)
- [License](#license)

---

## What it is

simple-lcp sits between your clients and your LLM providers. A client calls a **profile-scoped**
endpoint — `POST /<profile>/v1/chat/completions`, `GET /<profile>/v1/models` — and the control plane
decides which provider and model serve the request, applies that profile's tool permissions and
spending rules, and records what happened.

Everything in the app is either **that**, or a view over what happened.

## The profile is the unit of configuration

| field | meaning |
|---|---|
| `pool` | the ordered `(provider, model)` steps this profile may use — the order is the static fallback order |
| `routing` | `static` (follow the pool order) or `dynamic` (classify the request, then rank the pool) |
| `intents` | the task labels this profile can be given; the dynamic router scores only these |
| `breaker` | circuit-breaker thresholds applied to this profile's own pool |
| `permissions` | per-profile tool policy, applied on the request path |
| `budget` / `alerts` | scoped to provider, profile and API key — on the Alerts page, not on the profile |
| `modules` | optional components enabled for this profile |

## Pages

| page | what it shows |
|---|---|
| **Profiles** | the profiles, the API keys scoped to them, their cron jobs, their work-layer paths |
| **Models** | the capability matrix, the model registry, and where models come from |
| **Activity** | the request / cost / token overview and every log realm |
| **Usage** | spend per provider, live balances, the scrape cache |
| **Alerts** | alerts and budgets by subject (provider · profile · API key) |
| **Setup** | install wizard and module configuration |
| **Tasks** / **Fleet** | the work module: task tree and machines |

## How a request is handled

```
auth -> strip tools -> cache check -> provider chain -> calculate cost -> record
```

## Routing

Two modes, chosen per profile.

- **static** — walk the profile's pool in order, falling back to the next step when a provider
  fails.
- **dynamic** — classify the request against the profile's declared intents, score every step of
  the pool by declared capability, cost bias and circuit-breaker health, then apply the profile's
  rules.

A **margin gate** keeps the outcome deterministic: when the top two intents are too close to
separate, the router does not reorder and the static order stands. Circuit-breaker state is applied
throughout — degraded providers are probed, dead ones are skipped.

## Model capabilities

Capability scores are **declared data**: `src/api/data/declared_capabilities.json`, seeded into the
`model_capabilities` table, which is the matrix the router reads. There is no benchmark runner
inside the app.

## Optional modules

The default image is lean. Modules install from the **Setup** page into `LCP_MODULES_DIR`
(default `/opt/lcp-modules`), each in its own directory, where they survive container recreation.

| module | what it adds |
|---|---|
| `router` | in-process semantic task classifier (sentence-transformers) |
| `memory` | per-profile semantic memory backend (LanceDB) |

Build args `WITH_ROUTER=1` / `WITH_MEMORY=1` bake a module into the image instead of installing it
at runtime.

## Clients

- **Agent harnesses** — point the harness's OpenAI-compatible base URL at a profile path; LCP
  controls which tools the agent can use, what it spends and which provider it hits.
- **VS Code / GitHub Copilot Chat** — the
  [GitHub Copilot LLM Gateway](https://marketplace.visualstudio.com/items?itemName=arbs-io.github-copilot-llm-gateway)
  extension fetches `/v1/models` from LCP, so every profile appears in the model picker with its
  context window and capabilities.
- **Scripts and `curl`** — the API is OpenAI-compatible.

## Quick start

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp

cp .env.example .env
# edit .env: set LCP_SECRET_KEY (encrypts the provider keys stored in the DB)
# provider API keys are added in the dashboard: Providers -> Configuration

docker compose up -d            # http://localhost:8734
```

Send a request — the bare `/v1` paths use the default profile, `/<profile>/...` targets a named one:

```bash
curl http://localhost:8734/l2/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "deepseek-v4-pro",
       "messages": [{"role": "user", "content": "Hello!"}],
       "max_tokens": 50}'
```

## Configuration

Settings are **DB-backed** (`settings` table, `gateway_config:<section>` JSON blobs). There is no
`gateway.yaml` and no hot reload: the DB is seeded on first boot from `SEED_CONFIG`
(`src/api/config.py`), every edit made in the UI is written straight to the DB and persists across
restarts, and `config/gateway.example.yaml` documents the section shape.

Environment variables needed to bootstrap:

| var | default | purpose |
|---|---|---|
| `LCP_SECRET_KEY` | — | encrypts stored provider credentials (required; if unset a key is generated at `data/.lcp_secret_key`) |
| `COST_DB` | `/app/data/costs.db` | SQLite database |
| `LISTEN_PORT` | `8734` | listen port |
| `LCP_MODELS_PATHS` | `/v1/models,/models` | model-listing paths served per profile |
| `LCP_MODULES_DIR` | `/opt/lcp-modules` | where optional modules install |

### Relay and stream-admission controls (2026-11-26 retry-storm fixes)

These govern how a client-facing stream relates to the upstream generation. They exist because of
the 2026-11-26 incident: an engine queue saturation turned into a 116-minute retry storm because
abandoned generations were never cancelled and every client reconnect became another queue entry.

| var | default | purpose |
|---|---|---|
| `LCP_UPSTREAM_READ_TIMEOUT` | `900` | upstream socket read timeout in seconds (per read; a streaming socket is re-armed by every chunk). Keep this ≤ the client's own timeout — if LCP holds a corpse stream four times longer than the client would wait, nothing recovers the slot until LCP times out. Was 3600 during the incident; the client gave up at 900. |
| `LCP_MAX_STREAMS_PER_PROFILE` | `4` | admission cap: a profile with this many concurrent STREAMING requests in flight gets an immediate `503` + `Retry-After: 5` (error code `LCP-5029`) instead of being forwarded into a saturated upstream queue. `0` disables the guard entirely. Non-streaming calls are not counted (they are bounded by per-step timeouts). |

Related, not env-tunable: **cancel-on-disconnect is unconditional.** When a streaming client
disconnects (or any write-loop exit path runs), the handler closes the relay generator AND the raw
upstream reader behind it (`close_upstream_stream` in `src/api/request_pipeline.py`), so the engine
aborts the abandoned generation instead of decoding into a dead socket for the rest of its token
budget. There is deliberately no flag to turn this off — it is the difference between one slow
request and a storm.

Tests: `tests/test_stream_lifecycle.py`. Incident record: the task directory
`2026-11-25-lcp-alert-dedup-resolve` (INCIDENT-20261126-glm-retry-storm.md).

### Provider concurrency (`providers.<name>.max_streams`)

Declared per provider, in `gateway_config:providers`:

```json
"local-engine": { "api_base": "http://box:18300/v1", "models": ["m"], "max_streams": 8 }
```

| value | meaning |
|---|---|
| positive int | this provider serves at most N **streaming** requests at once, shared by **every** profile routed to it |
| absent / `0` | no declared ceiling (the default — LCP does not invent a capacity) |

**Why the ceiling belongs to the provider and not to the profile or the gateway.** The provider is
what runs out, and capacity differs by orders of magnitude between providers — one local box with 8
decode slots versus a cloud API that allows hundreds. A single gateway-wide number must be set for
one and is then wrong for the other. A per-profile cap bounds a *caller*, not the resource: measured
2026-11-26, 7 profiles routed to an 8-slot engine admitted up to 28 concurrent streams (12 opened
across 3 profiles → 0 rejected, engine queue 5). Only a per-provider limit composes with chains,
too: each attempt spends the capacity of the provider it lands on, so "the local box is full"
correctly means "try the next step", whereas a global counter would reject a request that had room
on the cloud path.

Enforcement sits beside the circuit-breaker gate, on every attempt about to go to the wire:

* a step whose provider is full is **skipped** (`provider_skipped_at_capacity`) and the chain falls
  over to the next step — the same shape as a tripped breaker, and consistent with the order the
  operator already declared in the chain;
* the request being admitted does **not** count itself: the handler registers a request as
  in-flight before the chain runs, so the gate excludes its own entry (`self_token`). Without that
  a provider capped at N admits only N-1;
* a full provider is **not a failure**: nothing is recorded against its health and it is never
  latched degraded for being busy;
* if **every** step is full, the caller gets `503` + `Retry-After` with code `LCP-5030`
  (`ProviderAtCapacityError`) — "come back shortly", not the `502` that would report a healthy
  gateway as broken;
* non-streaming calls are not gated (they hold no decode slot).

The per-profile cap stays as the separate *fairness* layer — it stops one caller consuming the
provider's whole budget — so the two are independent: fairness versus capacity.

Tests: `tests/test_provider_capacity.py`.

### Client-disconnect watch (`LCP_CLIENT_DISCONNECT_WATCH`)

A streaming request whose upstream is still silent — a cold prefill emits nothing for minutes after
its first chunk — leaves the relay blocked in `resp.read()`. Nothing is written to the client in
that window, so no write error can reveal that the caller has gone, and the decode slot stays held
until the upstream read timeout expires. Measured 2026-11-27 on an isolated harness with a 60 s
timeout: the client left at +5 s, the request ended at 60 s, and the slot was held **55 s after the
caller had left**. At the 900 s relay timeout that is a quarter of an hour of a zombie slot per
abandoned request, per chain attempt.

The relay now `select()`s over **both** descriptors before each read: upstream (bytes arrived) and
client (EOF). A client that vanishes during the prefill frees the slot in milliseconds.

| env | effect |
|---|---|
| unset / any value | watch ON (default) |
| `0` / `false` / `no` / `off` | watch OFF — the exact pre-2026-11-27 blocking behaviour |

Measured on the harness, one profile, black-hole upstream, client killed at +5 s:

| build | ended | slot held after the client left |
|---|---|---|
| fix on | 4.6 s | **0.0 s** |
| same code, watch off | 59.9 s | 54.9 s |
| previous image | 60.0 s | 55.0 s |

Three details worth keeping — each one produced a version that looked correct and did nothing, or
broke a request that was working:

* the selectable handle must be the **response object** (`resp.fileno()`), not `resp.fp.raw._sock`
  — `makefile()` leaves that socket object detached while its fd is live, so `select()` on it
  reports readable at once and the relay walks into a blocking read while looking correctly wired;
* the read must be `read1()`, not `read(8192)`. On a chunked body CPython keeps pulling chunk after
  chunk until it HAS 8192 bytes or hits EOF, so a small first chunk (the engine's 117-byte role
  delta) makes `select()` say "readable" and the read then parks in the socket for the whole
  prefill. Measured: 1 of 5 harness runs noticed the disconnect, the other 4 blocked the full 60 s,
  depending only on whether ≥8 KiB happened to be buffered when the read started. `_read_available()`
  coalesces while the socket is immediately ready, so the handler still gets multi-KiB blocks;
* the watch **fails open**. It is a watcher, and a watcher must never break a request. Production
  caught this on the first live call after the port: `HTTPResponse.fileno()` raises
  `AttributeError: 'NoneType' object has no attribute 'fileno'` once `fp` is gone, that escaped the
  watch, the stream died mid-flight and the chain failed over to a paid provider. Descriptors are
  now resolved once at setup (no fd ⇒ watch off) and every failure inside the wait returns
  "upstream", i.e. the pre-fix blocking read.
* the read timeout keeps its meaning: the silence deadline is enforced by the loop, and a request
  that never yields a *first byte* still fails over as `ProviderFirstByteTimeoutError` rather than
  recording a provider fault.

A disconnect is not a provider error: it raises `ClientDisconnectedError`, which the chain does not
treat as a failure and does not fail over — nobody is waiting for the answer.

Live on prod 2026-11-28 (three concurrent streams, client killed at +3 s): three
`client_disconnected_silent_upstream` events within milliseconds, zero `unhandled_error`, and a
fresh request completed in 1.0 s afterwards — the slots were actually released.

Tests: `tests/test_client_disconnect_watch.py`.

## Tests

```bash
python3 -m pytest                 # unit suite (the integration marker is excluded by default)
python3 -m pytest -m integration  # tests that require a running server
```

CI runs the suite on Python 3.11 and 3.12 — see `.github/workflows/ci.yml`.

## Status

`main` is the LCP v0.5.0 tree carried over in full, plus the first simplification milestones: the
profile-first UI, per-profile intents with the routing margin gate, the strip of the duplicated
transcript blobs, and the removal of the in-app benchmark runner. Commit history is the record of
what changed and why.

## License

AGPL-3.0 — see [LICENSE](LICENSE). simple-lcp is a derived work of
[LCP](https://github.com/aunttwister/lcp) by the same author.
