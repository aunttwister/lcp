"""Unit tests for 3-mode Smart Routing (Static · Smart Provider · Auto Tier)."""

from unittest.mock import MagicMock, patch

import pytest

from src.api import smart_routing as sr
from src.api.config import Config
from src.api.models import Base, get_engine
from src.api.cost_cache import init_settings
from src.ui import pages


def _make_config(tmp_path):
    engine = get_engine(str(tmp_path / "test.db"))
    Base.metadata.create_all(engine)
    store = init_settings(engine)
    cfg = Config(store=store)
    cfg.save()
    return cfg, engine


def test_classifier_config_roundtrip_and_validation(tmp_path):
    cfg, _ = _make_config(tmp_path)
    assert sr.get_classifier_config(cfg)["configured"] is False

    saved = sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1200)
    assert saved == {
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "timeout_ms": 1200,
        "configured": True,
    }

    # Timeout clamping
    clamped = sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=50)
    assert clamped["timeout_ms"] == sr.MIN_TIMEOUT_MS

    # Clearing disables cleanly
    cleared = sr.set_classifier_config(cfg, "", "", timeout_ms=1500)
    assert cleared["configured"] is False

    # Unknown provider rejected
    with pytest.raises(ValueError, match="Unknown provider"):
        sr.set_classifier_config(cfg, "no-such-provider", "m")


def test_profile_smart_config_roundtrip_and_validation(tmp_path):
    cfg, _ = _make_config(tmp_path)
    default = sr.get_profile_smart_config(cfg, "l2")
    assert default["mode"] == "static"
    assert default["explicit"] is False

    saved = sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-flash", "standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
    )
    assert saved["mode"] == "auto_tier"
    assert saved["explicit"] is True
    assert saved["tiers"]["trivial"] == "deepseek-v4-flash"

    with pytest.raises(ValueError, match="Invalid routing mode"):
        sr.set_profile_smart_config(cfg, "l2", "bogus_mode")


def test_classify_effort_parses_and_fails_open(tmp_path):
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)

    ok_body = '{"choices":[{"message":{"content":"complex"}}]}'
    with patch("src.api.smart_routing._post_chat_completions", return_value=(200, ok_body)) as mock_post, \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_effort("Design a distributed consensus protocol", cfg)
        assert res.tier == "complex"
        assert res.error == ""
        sent_payload = mock_post.call_args[0][1]
        assert sent_payload["max_tokens"] == 10
        assert sent_payload["temperature"] == 0
        assert sent_payload["chat_template_kwargs"] == {"enable_thinking": False}

    # Fails open on network error
    with patch("src.api.smart_routing._post_chat_completions", side_effect=TimeoutError("timed out")), \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_effort("Hello", cfg)
        assert res.tier is None
        assert "timed out" in res.error

    # SSRF guard blocks private network destinations
    with patch("src.server.endpoints._validate_api_base_destination", return_value="non-public address"):
        res = sr.classify_effort("Hello", cfg)
        assert res.tier is None
        assert "SSRF" in res.error


def test_resolve_smart_chain_modes_and_turn1_cache(tmp_path):
    sr.clear_tier_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)

    chain = [
        {"provider": "opencode", "model": "deepseek-v4-pro"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
    ]

    router = MagicMock()
    router._provider_available.return_value = True
    router._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    router._resolve_prefer.return_value = (None, None, [])
    router._decision_base.return_value = {}
    router._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [s for s in avail if s["model"] == target] + [s for s in avail if s["model"] != target]
    )

    # 1. Static mode -> handled=True, returns None (strict chain order)
    sr.set_profile_smart_config(cfg, "l2", "static")
    handled, res = sr.resolve_smart_chain(router, chain, [{"role": "user", "content": "hi"}], None, "l2", cfg)
    assert handled is True and res is None

    # 2. Smart Provider mode -> keeps step #1 model, zero classifier calls
    sr.set_profile_smart_config(cfg, "l2", "smart_provider")
    with patch("src.api.smart_routing.classify_effort") as mock_clf:
        handled, res = sr.resolve_smart_chain(router, chain, [{"role": "user", "content": "hi"}], None, "l2", cfg)
        assert handled is True
        assert res[0]["model"] == "deepseek-v4-pro"
        mock_clf.assert_not_called()

    # 3. Auto Tier mode -> calls classifier ONCE on Turn 1, reuses cache on Turn 2
    sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-flash", "standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
    )
    fake_res = sr.EffortResult(tier="trivial", latency_ms=95, provider="deepseek", model="deepseek-v4-flash")
    with patch("src.api.smart_routing.classify_effort", return_value=fake_res) as mock_clf:
        # Turn 1
        handled1, res1 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "say hello"}], None, "l2", cfg,
            conversation_id="conv-sticky-1",
        )
        assert handled1 is True
        assert res1[0]["model"] == "deepseek-v4-flash"
        assert mock_clf.call_count == 1

        # Turn 2 same conversation -> cached, zero additional AI calls
        handled2, res2 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "thanks"}], None, "l2", cfg,
            conversation_id="conv-sticky-1",
        )
        assert handled2 is True
        assert res2[0]["model"] == "deepseek-v4-flash"
        assert mock_clf.call_count == 1


def test_ui_renders_settings_classifier_and_profile_3_modes(tmp_path):
    cfg, engine = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(cfg, "l2", "auto_tier", tiers={"trivial": "deepseek-v4-flash"})

    settings_html = pages.render_settings_page(cfg, engine)
    assert "Routing classifier" in settings_html
    assert "scClassifierModel" in settings_html
    assert "scTestPrompt" in settings_html

    profile_html = pages.render_profile_detail_page(cfg, engine, "l2", {"tab": "chain"})
    assert "Smart Provider" in profile_html
    assert "Auto Tier" in profile_html
    assert "scTierTrivial" in profile_html
    assert "scTierComplex" in profile_html
