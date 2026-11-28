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
- [Deploying and operating](#deploying-and-operating)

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

The navigation is these eight pages. Every one of them returns 200 for a logged-in admin.

| page | what it shows |
|---|---|
| **Profiles** | the profiles, their provider/model pool, intents and tool policy, the API keys scoped to them |
| **Routing definitions** | the intent taxonomy and the board decisions the dynamic router ranks against |
| **Providers** | the providers, their type, credentials and live health |
| **Activity** | the request / cost / token overview and every log realm |
| **Conversations** | every captured conversation, with per-turn tokens and cost |
| **Usage** | spend per provider, live balances, the scrape cache |
| **Alerts** | alerts and budgets by subject (provider · profile · API key) |
| **Settings** | estate-level switches |

`/models`, `/logs`, `/in-progress` and `/work/*` are legacy URLs kept as redirects so old
bookmarks land somewhere true.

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

The default image is lean. Modules install at runtime into `LCP_MODULES_DIR`
(default `/opt/lcp-modules`), each in its own directory, where they survive container recreation.

| module | what it adds |
|---|---|
| `router` | in-process semantic task classifier (fastembed/ONNX, bge-small-en-v1.5) |
| `memory` | per-profile semantic memory backend (LanceDB) |

Build args `WITH_ROUTER=1` / `WITH_MEMORY=1` bake a module into the image instead of installing it
at runtime. Baking `router` adds roughly 400 MB (fastembed + ONNX runtime, no torch); `memory`
adds LanceDB.

## Clients

- **Agent harnesses** — point the harness's OpenAI-compatible base URL at a profile path; LCP
  controls which tools the agent can use, what it spends and which provider it hits.
- **VS Code / GitHub Copilot Chat** — the
  [GitHub Copilot LLM Gateway](https://marketplace.visualstudio.com/items?itemName=arbs-io.github-copilot-llm-gateway)
  extension fetches `/v1/models` from LCP, so every profile appears in the model picker with its
  context window and capabilities.
- **Scripts and `curl`** — the API is OpenAI-compatible.

## Quick start

Two compose files ship here. Pick by what you have.

**Standalone** — nothing but Docker. Uses named volumes, needs no host paths:

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
cp .env.example .env

# set both required values in .env
python3 -c "import secrets; print(secrets.token_hex(32))"      # -> LCP_ADMIN_TOKEN
python3 -c "import secrets; print(secrets.token_urlsafe(32))"  # -> LCP_SECRET_KEY

docker compose -f docker-compose.quickstart.yml up -d
# -> http://localhost:8734  ·  log in with your LCP_ADMIN_TOKEN
```

`/health` returning `{"status": "ok", ...}` means the gateway is up. The two required values are
not optional: without `LCP_ADMIN_TOKEN` the process refuses to start rather than serve the
dashboard to anyone who can reach the port.

**Estate** — when there is an existing on-disk agent estate (a task tree, harness profiles, a
cron spool) the dashboard should read. `docker-compose.yml` bind-mounts those by absolute host
path, so it needs six variables and will not guess them:

```bash
cat > host-paths.env <<'EOF'
LCP_HOST_DATA_DIR=/srv/lcp/data
LCP_HOST_MODULES_DIR=/srv/lcp/modules
LCP_HOST_WORK_TREE=/srv/agent-estate/tasks
LCP_HOST_PROFILES_DIR=/srv/agent-estate/profiles
LCP_HOST_SHARED_SKILLS=/srv/agent-estate/skills
LCP_HOST_CRON_OPS_DIR=/srv/lcp/cron-ops
EOF
docker compose --env-file host-paths.env up -d --build
```

Omitting the file fails loudly (`required variable LCP_HOST_DATA_DIR is missing a value`) rather
than mounting an empty directory, because an empty mount renders as "no data" and is
indistinguishable from a genuinely empty estate.

Then add a provider (**Providers → Add**, with its API base URL and key) and send a request —
the bare `/v1` paths use the default profile, `/<profile>/...` targets a named one:

```bash
curl http://localhost:8734/l2/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer lcp-..." \
  -d '{"model": "your-model-name",
       "messages": [{"role": "user", "content": "Hello!"}],
       "max_tokens": 50}'
```

The proxy surface authenticates with a per-profile API key, never with the admin session cookie.
Issue one from **Profiles → API keys**.

Deploying it, configuring a provider, or operating an estate: **[DEPLOY.md](DEPLOY.md)** carries the
full sequence, the two compose shapes, the mount table and every failure mode with its fix.

Contributing code: **[AGENTS.md](AGENTS.md)** carries the rules an AI coding agent needs — the test
contract, commit format, and how a UI change is actually verified.

## Configuration

Settings are **DB-backed** (`settings` table, `gateway_config:<section>` JSON blobs). There is no
`gateway.yaml` and no hot reload: the DB is seeded on first boot from `SEED_CONFIG`
(`src/api/config.py`), every edit made in the UI is written straight to the DB and persists across
restarts, and `config/gateway.example.yaml` documents the section shape.

Environment variables needed to bootstrap:

| var | default | purpose |
|---|---|---|
| `LCP_ADMIN_TOKEN` | — | **required**; the admin token. Unset ⇒ the process refuses to start (see `LCP_ALLOW_ANONYMOUS_ADMIN` below). |
| `LCP_SECRET_KEY` | — | encrypts stored provider credentials and derives the session-cookie key. If unset a key is generated at `data/.lcp_secret_key` inside the volume. |
| `COST_DB` | `/app/data/costs.db` | SQLite database |
| `LISTEN_PORT` | `8734` | listen port |
| `LCP_MODELS_PATHS` | `/v1/models,/models` | model-listing paths served per profile |
| `LCP_MODULES_DIR` | `/opt/lcp-modules` | where optional modules install |
| `LCP_ALLOW_ANONYMOUS_ADMIN` | — | **dev only.** Runs the admin surface with no token. Never set it on a reachable host. |
| `LCP_SSRF_ALLOWLIST` | — | comma-separated CIDRs that provider `api_base` URLs may point at, e.g. `192.168.1.0/24` for a LAN inference box. Private ranges are refused by default. |
| `LCP_EVIDENCE_SIGNING_KEY` | generated | key for signing exported evidence packs (`/export`). |
| `LCP_ESTATE` | hostname | name recorded in an exported evidence pack. |

Admin SSO (OIDC) is configured per **instance**, not per app — copy `.env.oidc.example` to the
name the compose file reads and fill in all five values:

### Running against a local model server (read this before the first 403)

Provider `api_base` URLs are SSRF-checked, and **private address ranges are refused by default** —
`10/8`, `172.16/12`, `192.168/16`, `127/8`, link-local and the IPv6 equivalents. A gateway
pointed at Ollama, vLLM or llama.cpp on `http://192.168.x.y:...` or `http://host.docker.internal`
fails with a destination-refused error until that range is allow-listed:

```
LCP_SSRF_ALLOWLIST=192.168.1.0/24
```

This is deliberate: the provider test and discovery endpoints fetch a URL the operator types in,
so an unrestricted gateway is a request-forgery proxy into the local network. Allow-list the one
CIDR the model server lives on, not `0.0.0.0/0`. Note that inside a container `localhost` is the
container itself — use `host.docker.internal` (Docker Desktop) or the host's LAN address.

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

2,857 tests collect on a clean clone. CI runs the suite on Python 3.11 and 3.12 — see
`.github/workflows/ci.yml`, which also runs `scripts/config-parity.py --seed` so a config that
would break a deployment cannot pass green.

## Status

Early. The gateway path — auth, routing, tool policy, cost recording, streaming, failover, admin
auth — is the part that has run in production continuously and is covered by the suite. The
reporting surfaces around it are newer and still moving; a page that looks empty may be an empty
estate rather than a bug, and the `Pages` table above is the current set, not a roadmap.

`main` carries the LCP v0.5.0 tree plus the simplification work: the profile-first UI, per-profile
intents with the routing margin gate, the removal of duplicated transcript blobs, and the removal
of the in-app benchmark runner. Commit history is the record of what changed and why.

## License

AGPL-3.0 — see [LICENSE](LICENSE). simple-lcp is a derived work of
[LCP](https://github.com/aunttwister/lcp) by the same author.

## Deploying and operating

**[DEPLOY.md](DEPLOY.md)** — the deployment and operations manual. Both compose shapes and which
one to pick, the required values and why they are required, the provider/first-request sequence,
the SSRF allow-list for local model servers, per-instance OIDC, the mount table, Terraform /
Kubernetes constraints, and a failure-mode table keyed by the error text you will actually see.

**[AGENTS.md](AGENTS.md)** — the rules for changing this code, written for AI coding agents: the
test contract, commit format, and how a UI change is verified. Kept at that filename because that
is the name agents auto-read.

Other docs: [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md),
[docs/DESIGN.md](docs/DESIGN.md), [docs/routing-design.md](docs/routing-design.md),
[docs/semantic-routing.md](docs/semantic-routing.md), [CHANGELOG.md](CHANGELOG.md).
