"""The admin API can SET the provider ceiling — otherwise max_streams is not a product feature.

A config key that can only be written by hand into the DB is a deployment hack, not a feature:
the operator must be able to declare "this provider serves N streams" from the provider surface,
the same place api_base and models are set.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.server import LCPHandler


class _H(LCPHandler):
    def __init__(self, path="/api/providers/sparks", method="POST", body=None):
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
        self.config.providers = {"sparks": {"api_base": "http://s/v1", "models": ["m"]}}
        self.config.raw = {"providers": {"sparks": {"api_base": "http://s/v1", "models": ["m"]}}}
        self._body = json.dumps(body or {}).encode()
        self._sent = {}

    def _read_body(self):
        return json.loads(self._body)

    def _send_json(self, data, status=200, headers=None):
        self._sent = {"data": data, "status": status, "headers": headers}

    def _audit(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _no_side_effects():
    with patch("src.server.endpoints._auto_learn_model_contexts"), \
         patch("src.server.endpoints._wire_provider_plugin"), \
         patch("src.server.endpoints._credential_store_for", return_value=None), \
         patch("src.server.endpoints._provider_type_store_for", return_value=None), \
         patch("src.server.endpoints.resolve_service", return_value=None), \
         patch("src.api.cost_cache.get_refresher", return_value=MagicMock()):
        yield


class TestProviderMaxStreamsApi:
    def test_set_cap(self):
        h = _H(body={"max_streams": 8})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 200, h._sent
        assert h.config.raw["providers"]["sparks"]["max_streams"] == 8
        h.config.save.assert_called_once()

    def test_string_number_is_accepted(self):
        """Admin surfaces and JSON forms send strings; reject the value, not the syntax."""
        h = _H(body={"max_streams": "8"})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["max_streams"] == 8

    def test_zero_or_null_clears_the_ceiling(self):
        h = _H(body={"max_streams": 0})
        h.config.raw["providers"]["sparks"]["max_streams"] = 8
        h._serve_provider_update("sparks")
        assert "max_streams" not in h.config.raw["providers"]["sparks"]
        assert h._sent["status"] == 200

    def test_garbage_is_rejected_and_not_written(self):
        h = _H(body={"max_streams": "eight"})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 400
        assert "max_streams" not in h.config.raw["providers"]["sparks"]
        h.config.save.assert_not_called()

    def test_other_fields_are_untouched(self):
        h = _H(body={"max_streams": 4})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["api_base"] == "http://s/v1"
        assert h.config.raw["providers"]["sparks"]["models"] == ["m"]

    def test_absent_field_leaves_no_key(self):
        """Not sending max_streams must not create one — that would gate a provider
        the operator never capped."""
        h = _H(body={"api_base": "http://new/v1"})
        h._serve_provider_update("sparks")
        assert "max_streams" not in h.config.raw["providers"]["sparks"]
