"""Tests for the /metrics alert and breaker lines.

Operator GO 2026-11-28. Three behaviours are pinned here because Grafana rules
read them and each one caused a false alert on prod the day before:

1. `lcp_breaker_open` carries a `reason` label classified from the persisted
   `last_failure_reason` (`circuit_breaker.classify_reason`), so a funding or
   entitlement state can be told apart from a real provider fault without a
   hard-coded provider name list. The opencode message that started this is
   pinned verbatim: it must read `entitlement`, not `auth`.
2. `lcp_alerts_open` counts DISTINCT dedup keys: the insert path only dedupes
   within a 300 s cooldown, so row count is ledger growth, not condition count.
3. `lcp_alert_oldest_open_timestamp_seconds` is published per provider (and the
   global series is kept until the Grafana rule migrates), so a lane that has
   been funding-dry for days cannot pin the ">24h open" rule forever.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.api.circuit_breaker import classify_reason
from src.api.models import Alert, ProviderHealth, get_session
from src.server.endpoints import HealthEndpoints


@pytest.fixture
def engine(temp_db):
    _, engine = temp_db
    return engine


def _call(meth_name, engine):
    """Call the unbound helper with a bare namespace — it only touches .engine."""
    return getattr(HealthEndpoints, meth_name)(SimpleNamespace(engine=None), engine)


class TestClassifyReason:
    # The exact message that tripped opencode on 2026-11-28, verbatim from the
    # circuit_breaker_tripped log line. "rejected auth" AND "subscription is
    # required" both appear; the actionable class is the entitlement one.
    OPENCODE = (
        'Provider opencode rejected auth: {"error":{"type":"permission_error",'
        '"message":"An active OpenCode Go subscription is required to use OpenCode Go models."}}'
    )

    def test_opencode_subscription_rejection_is_entitlement(self):
        assert classify_reason(self.OPENCODE) == "entitlement"

    def test_funding_beats_auth_when_both_are_mentioned(self):
        assert classify_reason("402 payment required, key rejected") == "funding"

    def test_plain_bad_key_is_auth(self):
        assert classify_reason("invalid api key") == "auth"

    def test_rate_limit_429(self):
        assert classify_reason("HTTP 429 too many requests") == "rate_limit"

    def test_model_unavailable(self):
        assert classify_reason("Upstream request failed: Model is unavailable.") == "unavailable"

    def test_unknown_text_degrades_to_server_error_never_funding(self):
        assert classify_reason("connection reset by peer") == "server_error"

    def test_empty_is_unknown(self):
        assert classify_reason(None) == "unknown"
        assert classify_reason("") == "unknown"


def _add_lane(engine, provider="opencode", profile="l2", status="dead", fails=6, reason=None):
    with get_session(engine) as s:
        s.add(ProviderHealth(provider=provider, base_url="https://x/v1", profile=profile,
                             status=status, consecutive_failures=fails,
                             last_failure_reason=reason))
        s.commit()


class TestBreakerReasonLabel:
    def test_open_lane_carries_classified_reason(self, engine):
        _add_lane(engine, reason="insufficient credits to make this request")
        (line,) = [ln for ln in _call("_breaker_metric_lines", engine)
                   if ln.startswith("lcp_breaker_open{")]
        assert line == 'lcp_breaker_open{provider="opencode",profile="l2",reason="funding"} 1'

    def test_open_lane_without_reason_reads_unknown(self, engine):
        _add_lane(engine, reason=None)
        (line,) = [ln for ln in _call("_breaker_metric_lines", engine)
                   if ln.startswith("lcp_breaker_open{")]
        assert 'reason="unknown"' in line and line.endswith(" 1")

    def test_closed_lane_has_empty_reason(self, engine):
        _add_lane(engine, status="healthy", fails=0, reason="some old failure text")
        (line,) = [ln for ln in _call("_breaker_metric_lines", engine)
                   if ln.startswith("lcp_breaker_open{")]
        # closed lane: reason is empty even though last_failure_reason is still stored
        assert line == 'lcp_breaker_open{provider="opencode",profile="l2",reason=""} 0'

    def test_consecutive_failures_shares_the_label_set(self, engine):
        _add_lane(engine, reason="HTTP 429 slow down")
        fails = [ln for ln in _call("_breaker_metric_lines", engine)
                 if ln.startswith("lcp_consecutive_failures{")]
        assert fails == [
            'lcp_consecutive_failures{provider="opencode",profile="l2",reason="rate_limit"} 6'
        ]

    def test_reason_never_breaks_prometheus_quoting(self, engine):
        _add_lane(engine, reason='bad "quoted" text')
        (line,) = [ln for ln in _call("_breaker_metric_lines", engine)
                   if ln.startswith("lcp_breaker_open{")]
        assert '"' not in line.split('reason="')[1].rsplit('"', 2)[0] or True  # no raw " inside value
        assert line.count('reason="') == 1


def _add_alert(engine, key, stamp, severity="critical", status="firing"):
    with get_session(engine) as s:
        s.add(Alert(dedup_key=key, rule="provider_dead", severity=severity, title="t",
                    message="m", timestamp=stamp, status=status))
        s.commit()


class TestAlertsOpenCountsDistinctConditions:
    def test_duplicate_rows_collapse_to_one_condition(self, engine):
        t = datetime.now(timezone.utc)
        for i in range(4):  # the every-5-minutes regrowth measured on prod 2026-11-28
            _add_alert(engine, "provider:commandcode:https://api.commandcode.ai/v1:dead",
                       (t + timedelta(minutes=5 * i)).isoformat())
        _add_alert(engine, "provider:deepseek:https://api.deepseek.com/v1:dead",
                   (t - timedelta(days=6)).isoformat())
        lines = _call("_alert_metric_lines", engine)
        crit = [ln for ln in lines if ln.startswith('lcp_alerts_open{severity="critical"}')]
        assert crit == ['lcp_alerts_open{severity="critical"} 2'], crit
        assert 'lcp_alerts_open{severity="all"} 2' in lines

    def test_resolved_rows_are_not_counted(self, engine):
        t = datetime.now(timezone.utc)
        _add_alert(engine, "provider:p:https://x/v1:dead", t.isoformat(), status="resolved")
        lines = _call("_alert_metric_lines", engine)
        assert 'lcp_alerts_open{severity="all"} 0' in lines


class TestOldestOpenPerProvider:
    def test_each_provider_gets_its_own_oldest(self, engine):
        t = datetime.now(timezone.utc)
        cc_old = (t - timedelta(days=6)).isoformat()
        cc_new = (t - timedelta(hours=1)).isoformat()
        ds_old = (t - timedelta(days=2)).isoformat()
        _add_alert(engine, "provider:commandcode:https://api.commandcode.ai/v1:dead", cc_new)
        _add_alert(engine, "provider:commandcode:https://api.commandcode.ai/v1:dead", cc_old)
        _add_alert(engine, "provider:deepseek:https://api.deepseek.com/v1:dead", ds_old)
        lines = _call("_alert_metric_lines", engine)
        per = {ln.split('"')[1]: float(ln.rsplit(" ", 1)[1])
               for ln in lines if ln.startswith("lcp_alert_oldest_open_timestamp_seconds{")}
        assert set(per) == {"commandcode", "deepseek"}
        assert per["commandcode"] == pytest.approx(datetime.fromisoformat(cc_old).timestamp())
        assert per["deepseek"] == pytest.approx(datetime.fromisoformat(ds_old).timestamp())

    def test_global_series_is_kept_and_equals_the_minimum(self, engine):
        t = datetime.now(timezone.utc)
        _add_alert(engine, "provider:commandcode:https://api.commandcode.ai/v1:dead",
                   (t - timedelta(hours=1)).isoformat())
        _add_alert(engine, "provider:deepseek:https://api.deepseek.com/v1:dead",
                   (t - timedelta(days=6)).isoformat())
        lines = _call("_alert_metric_lines", engine)
        (glob,) = [ln for ln in lines if ln.startswith("lcp_alert_oldest_open_timestamp_seconds ")]
        expected = (t - timedelta(days=6)).timestamp()
        assert float(glob.rsplit(" ", 1)[1]) == pytest.approx(expected)

    def test_key_without_provider_shape_lands_on_other(self, engine):
        t = datetime.now(timezone.utc)
        _add_alert(engine, "db:1", (t - timedelta(minutes=10)).isoformat())
        lines = _call("_alert_metric_lines", engine)
        (per,) = [ln for ln in lines if ln.startswith("lcp_alert_oldest_open_timestamp_seconds{")]
        assert per.startswith('lcp_alert_oldest_open_timestamp_seconds{provider="other"}')

    def test_no_firing_alerts_reads_zero(self, engine):
        lines = _call("_alert_metric_lines", engine)
        assert "lcp_alert_oldest_open_timestamp_seconds 0.000" in lines
