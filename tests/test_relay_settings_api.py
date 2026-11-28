"""The global relay default is operator-settable from the Settings page.

Why a global value exists at all when the ceiling is per provider: a provider
added tomorrow must be bounded without anybody remembering to set one. Why the
page reports its SOURCE: "900 because nobody said otherwise" and "900 because
the compose env pinned it" look identical on screen and behave differently the
moment somebody edits the page.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.server import LCPHandler


class _H(LCPHandler):
    def __init__(self, path="/api/settings/relay", method="POST", body=None):
        self.path = path
        self.command = method
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"
        self.raw_requestline = f"{method} {path} HTTP/1.1".encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.rfile = MagicMock()
        self.engine = None
        self.config = MagicMock()
        self.config.relay = {}
        self.config.raw = {"relay": {}, "providers": {"sparks": {"api_base": "http://s/v1"}}}
        self._body = json.dumps(body or {}).encode()
        self._sent = {}

    def _read_body(self):
        return json.loads(self._body)

    def _send_json(self, data, status=200, headers=None):
        self._sent = {"data": data, "status": status, "headers": headers}

    def _audit(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("LCP_UPSTREAM_READ_TIMEOUT", raising=False)


class _Store:
    """Stand-in for the settings store: only a real row counts as an operator
    decision, which is what the source label reports."""

    def __init__(self, sections=None):
        self.sections = sections or {}

    def get_config_section(self, name, default=None):
        return self.sections.get(name, default)


class TestRelaySettingsApi:
    def test_get_reports_the_default_when_nothing_is_set(self):
        h = _H(method="GET")
        h._serve_relay_settings_api()
        d = h._sent["data"]
        assert d["upstream_read_timeout_s"] is None
        assert d["effective_s"] == 900.0
        assert d["source"] == "default"
        assert d["min_s"] == 30

    def test_get_reports_a_stored_value_and_its_source(self):
        h = _H(method="GET")
        h.config.relay = {"upstream_read_timeout_s": 240}
        h.config._store = _Store({"relay": {"upstream_read_timeout_s": 240}})
        h._serve_relay_settings_api()
        d = h._sent["data"]
        assert d["upstream_read_timeout_s"] == 240
        assert d["effective_s"] == 240
        assert d["source"] == "settings"

    def test_a_seed_default_is_not_reported_as_an_operator_choice(self):
        """The section always looks set because the seed fills it in. Reporting
        the shipped 900 as "set here" would tell the operator their edit took
        effect when what they are reading is the default nobody chose."""
        h = _H(method="GET")
        h.config.relay = {"upstream_read_timeout_s": 900}
        h.config._store = _Store({})
        h._serve_relay_settings_api()
        d = h._sent["data"]
        assert d["effective_s"] == 900.0
        assert d["source"] == "default"

    def test_get_says_when_the_env_pinned_it(self):
        h = _H(method="GET")
        with patch.dict("os.environ", {"LCP_UPSTREAM_READ_TIMEOUT": "600"}, clear=False):
            h._serve_relay_settings_api()
        d = h._sent["data"]
        assert d["source"] == "env"
        assert d["env_value"] == "600"
        assert d["effective_s"] == 600

    def test_get_lists_provider_overrides(self):
        h = _H(method="GET")
        h.config.providers = {"sparks": {"read_timeout_s": 120}, "cloud": {"api_base": "x"}}
        h._serve_relay_settings_api()
        assert h._sent["data"]["provider_overrides"] == {"sparks": 120}

    def test_post_persists_and_saves(self):
        h = _H(body={"upstream_read_timeout_s": 300})
        h._serve_relay_settings_update_api()
        assert h._sent["status"] == 200, h._sent
        assert h.config.raw["relay"]["upstream_read_timeout_s"] == 300.0
        h.config.save.assert_called_once()

    def test_post_rejects_below_the_floor_with_a_reason(self):
        h = _H(body={"upstream_read_timeout_s": 10})
        h._serve_relay_settings_update_api()
        assert h._sent["status"] == 400
        assert "at least 30" in h._sent["data"]["error"]
        h.config.save.assert_not_called()

    def test_post_rejects_garbage(self):
        h = _H(body={"upstream_read_timeout_s": "soon"})
        h._serve_relay_settings_update_api()
        assert h._sent["status"] == 400
        h.config.save.assert_not_called()

    def test_post_requires_the_field(self):
        h = _H(body={})
        h._serve_relay_settings_update_api()
        assert h._sent["status"] == 400

    def test_post_keeps_other_relay_keys(self):
        """The section may grow; a save of one field must not drop the rest."""
        h = _H(body={"upstream_read_timeout_s": 120})
        h.config.relay = {"upstream_read_timeout_s": 900, "future_key": "keep me"}
        h._serve_relay_settings_update_api()
        assert h.config.raw["relay"]["future_key"] == "keep me"
        assert h.config.raw["relay"]["upstream_read_timeout_s"] == 120.0


class TestRelaySectionIsRegistered:
    """A config section that is not in ALL_SECTIONS is written into ``raw`` and
    then never persisted: it reads back correctly for the life of the process and
    reverts on the next restart. This one assertion is the difference between a
    setting and a session-long illusion."""

    def test_relay_is_in_all_sections(self):
        from src.api.config import ALL_SECTIONS
        assert "relay" in ALL_SECTIONS

    def test_relay_has_a_seed_default(self):
        from src.api.config import SEED_CONFIG
        assert SEED_CONFIG["relay"]["upstream_read_timeout_s"] == 900
