"""Provider-alert lifecycle: fan-out and resolve.

Task 2026-11-25-lcp-alert-dedup-resolve, Phase 1.

Two defects are reproduced here, deliberately, as FAILING tests against the
code as it stands at the start of this task:

1. FAN-OUT — ``provider_health`` is keyed per ``(provider, base_url, profile)``
   and the provider ``dedup_key`` embeds the profile, so one engine outage that
   every profile routes to produces N alert rows. Measured live 2026-11-23:
   one Spark restart -> 6 degraded + 6 dead = 12 rows for 7 profiles.

2. NO-RESOLVE — ``AlertManager.resolve()`` exists but nothing in the provider
   path ever calls it. Recovery fires a NEW ``circuit_breaker_recovery`` row
   and leaves the ``dead`` row ``status='firing'`` forever. Measured live
   2026-11-25: 897 of 1,026 rows stuck firing, 209 of them for a provider
   that had been drained since 11-22.

Phase 2 flips the fan-out tests green; Phase 3 flips the resolve tests green.
Neither defect is fixable by configuration — both are in this code path.
"""

from unittest.mock import MagicMock, patch

import pytest

from src.api.models import Alert, get_session


PROFILES = ("l1", "l2", "career", "cron", "coder", "blog", "macbook")
BASE_URL = "http://192.168.1.107:18300/v1"
PROVIDER = "local-sparks"


@pytest.fixture
def cb_with_db(temp_db):
    """A CircuitBreaker that persists to a temp DB, wired to a real AlertManager.

    This is the production shape: ``_fire_transition_alert`` resolves the
    ``alert_manager`` service from the runtime and falls back to the singleton,
    so both are bound here to the same DB engine.
    """
    from src.api.circuit_breaker import CircuitBreaker
    from src.api.alert_manager import AlertManager

    db_path, engine = temp_db

    cfg = MagicMock()
    cfg.circuit_breaker = {
        "failures_degraded": 3,
        "failures_dead": 6,
        "degraded_cooldown_seconds": 30,
        "dead_cooldown_seconds": 120,
    }
    cfg.profiles = {p: {} for p in PROFILES}
    cfg.providers = {"local-sparks": {"type": "local", "base_url": BASE_URL}}

    breaker = CircuitBreaker(cfg)
    breaker.attach_engine(engine)

    am = AlertManager(engine)

    # Route both the runtime lookup and the module singleton to this manager.
    with patch("src.api.runtime.resolve_service", return_value=am), \
         patch("src.api.alert_manager.get_alert_manager", return_value=am):
        import src.api.alert_manager as am_module
        am_module._alert_manager = am
        yield breaker, am, engine


def _alerts(engine):
    with get_session(engine) as session:
        return session.query(Alert).order_by(Alert.id).all()


def _fail_all_profiles(breaker):
    """Trip the breaker dead for every profile — one engine outage."""
    for _ in range(6):
        for profile in PROFILES:
            breaker.record_failure(PROVIDER, BASE_URL, profile,
                                   error_type="ProviderConnectionError",
                                   error_reason="[Errno 111] Connection refused")


# ── Defect 1: fan-out ────────────────────────────────────────────────────────

class TestAlertFanOut:
    def test_one_outage_yields_one_row_per_status_not_per_profile(self, cb_with_db):
        """A single outage on a lane serving 7 profiles must open ONE alert.

        CURRENT BEHAVIOUR (the defect): 7 profiles x (degraded + dead) = 14 rows
        for a single engine event. Target: one row per status transition,
        carrying the affected profiles in its metadata.
        """
        breaker, am, engine = cb_with_db
        _fail_all_profiles(breaker)

        rows = _alerts(engine)
        provider_rows = [r for r in rows if r.dedup_key.startswith(f"provider:{PROVIDER}")]

        distinct_keys = {r.dedup_key for r in provider_rows}
        assert len(distinct_keys) <= 2, (
            f"FAN-OUT: one outage across {len(PROFILES)} profiles produced "
            f"{len(distinct_keys)} distinct alert keys ({len(provider_rows)} rows): "
            f"{sorted(distinct_keys)}. Expected at most 2 (one per status)."
        )

    def test_fanout_key_does_not_embed_the_profile(self, cb_with_db):
        """The dedup key must identify the PROVIDER, not a single route to it."""
        breaker, am, engine = cb_with_db
        for _ in range(3):  # trip the degraded threshold on each profile
            breaker.record_failure(PROVIDER, BASE_URL, "l1",
                                   error_type="ProviderConnectionError",
                                   error_reason="[Errno 111] Connection refused")
            breaker.record_failure(PROVIDER, BASE_URL, "l2",
                                   error_type="ProviderConnectionError",
                                   error_reason="[Errno 111] Connection refused")

        keys = {r.dedup_key for r in _alerts(engine)
                if r.dedup_key.startswith("provider:") and r.rule != "circuit_breaker_recovery"}
        assert len(keys) == 1, (
            f"FAN-OUT: two profiles on the SAME (provider, base_url) produced "
            f"{len(keys)} keys: {sorted(keys)}. The key must not include the profile."
        )

    def test_no_information_is_lost_when_aliasing_profiles(self, cb_with_db):
        """Deduping must not hide WHICH profiles were affected."""
        breaker, am, engine = cb_with_db
        _fail_all_profiles(breaker)

        provider_rows = [r for r in _alerts(engine) if r.dedup_key.startswith(f"provider:{PROVIDER}")]
        assert provider_rows, "no provider alert was raised at all"

        import json
        seen = set()
        for r in provider_rows:
            meta = json.loads(r.metadata_json or "{}")
            seen.update(meta.get("profiles") or [])
        assert set(PROFILES).issubset(seen), (
            f"profiles lost by dedup: expected all of {sorted(PROFILES)}, "
            f"row metadata carries {sorted(seen)}"
        )


# ── Defect 2: nothing ever resolves ──────────────────────────────────────────

class TestAlertResolve:
    def test_recovery_resolves_the_dead_row(self, cb_with_db):
        """Recovering must CLOSE the failure row, not just open a recovery row.

        CURRENT BEHAVIOUR (the defect): the ``dead`` row stays status='firing'
        forever; recovery only appends a separate ``...:recovered`` row.
        """
        breaker, am, engine = cb_with_db
        _fail_all_profiles(breaker)

        dead_before = [r for r in _alerts(engine)
                       if r.dedup_key.startswith(f"provider:{PROVIDER}") and r.status == "firing"]
        assert dead_before, "setup failed: expected a firing provider alert"

        # The engine comes back.
        for profile in PROFILES:
            breaker.record_success(PROVIDER, BASE_URL, profile)

        still_firing = [
            r for r in _alerts(engine)
            if r.dedup_key.startswith(f"provider:{PROVIDER}")
            and r.status == "firing"
            and r.rule in ("provider_dead", "provider_degraded")
        ]
        assert not still_firing, (
            f"NO-RESOLVE: after recovery, {len(still_firing)} provider_dead/degraded "
            f"row(s) are still status='firing' "
            f"(keys: {sorted({r.dedup_key for r in still_firing})}). "
            f"Recovery must call AlertManager.resolve() on the failure key."
        )

    def test_resolved_rows_carry_a_resolved_at(self, cb_with_db):
        """A closed alert must record WHEN it closed — that is the audit trail."""
        breaker, am, engine = cb_with_db
        _fail_all_profiles(breaker)
        for profile in PROFILES:
            breaker.record_success(PROVIDER, BASE_URL, profile)

        resolved = [r for r in _alerts(engine)
                    if r.dedup_key.startswith(f"provider:{PROVIDER}") and r.status == "resolved"]
        assert resolved, "NO-RESOLVE: nothing was marked resolved at all"
        assert all(r.resolved_at for r in resolved), (
            "resolved rows must carry resolved_at; got "
            f"{[(r.dedup_key, r.resolved_at) for r in resolved]}"
        )

    def test_recovery_row_is_preserved_as_audit_trail(self, cb_with_db):
        """Closing the failure must not delete the recovery record."""
        breaker, am, engine = cb_with_db
        _fail_all_profiles(breaker)
        for profile in PROFILES:
            breaker.record_success(PROVIDER, BASE_URL, profile)

        recovery_rules = [r for r in _alerts(engine) if r.rule == "circuit_breaker_recovery"]
        assert recovery_rules, (
            "the circuit_breaker_recovery row is the 'when did it come back' record "
            "and must still be written"
        )
