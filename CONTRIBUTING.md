# Contributing to `simple-lcp`

Thanks for your interest! `simple-lcp` is a self-hosted, single-process LLM control plane backed by SQLite. This guide covers local development, testing, migrations, and opening a clean PR.

---

## Development Setup

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp

python3 -m venv .venv
source .venv/bin/activate

pip install -e '.[dev]'
```

Run locally for development (throwaway anonymous admin mode — **never** use `LCP_ALLOW_ANONYMOUS_ADMIN=1` on any reachable host):

```bash
COST_DB=/tmp/lcp-dev.db LCP_ALLOW_ANONYMOUS_ADMIN=1 python3 -m src.main
# -> http://localhost:8734
```

---

## Verification Loop

Run these checks before opening a PR:

```bash
python3 -m pytest -x -q                  # fast iteration loop
python3 -m pytest                        # full suite (2,918+ tests)
python3 scripts/config-parity.py --seed  # validates SEED_CONFIG against live rules
python3 -m alembic heads                 # must print exactly one head
```

- Every behaviour change needs a test. Resolve contradicting old tests rather than ignoring or disabling them.
- Do not pin collection counts or route-table sizes as assertions — assert the property, not the cardinality.
- UI pages are server-rendered HTML + inline JS: exercise the rendered route as an authenticated admin and confirm HTTP 200 with real content.

---

## Project Layout

- `src/main.py` — entry point (fail-closed auth, SQLite schema init, Component Runtime)
- `src/api/` — core gateway logic (`config`, `models`, `request_pipeline`, `router`, `smart_routing`, `wire_anthropic`, `circuit_breaker`, `key_manager`, `credential_store`, `cost_estimator`, `alert_manager`, `conv_store`, `evidence_export`)
- `src/server/` — stdlib `http.server` layer (`handler.py`, `router.py`, and entity-owned endpoint mixins under `src/server/api/`)
- `src/ui/` — Jinja2 server-rendered dashboard (`pages.py`, `dashboard.py`, `templates/jinja/`)
- `alembic/versions/` — SQLite schema migrations (single linear head)
- `tests/` — pytest suite (unit + in-process HTTP handler tests)

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [AGENTS.md](AGENTS.md) for architectural invariants.

---

## Commit Style

Use [Conventional Commits](https://www.conventionalcommits.org/) with a factual rationale naming what was measured/verified:

`type(scope): what changed and why the change is correct`

Types: `feat`, `fix`, `ui`, `docs`, `refactor`, `test`, `chore`, `ci`.

---

## Code Guidelines

- Python 3.11+, stdlib-first. Do not add an external service (Postgres, Redis, etc.) when SQLite suffices.
- Configuration is DB-backed (`settings` table, seeded from `src/api/config.py` `SEED_CONFIG`).
- Every operator-supplied URL that the server fetches must pass through `_validate_api_base_destination` (SSRF guard).
- Log with `structlog` structured key/value events rather than `print`.
- Never commit real host paths, `.env`, `host-paths.env`, `.env.*-oidc`, or API keys.

---

## Issues & Security

- Feature requests and bugs → GitHub Issues.
- Security vulnerabilities → follow [SECURITY.md](SECURITY.md) (private reporting only).
