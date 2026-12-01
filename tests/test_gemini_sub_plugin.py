"""Tests for the gemini subscription cost plugin + wire selection (CUR-365)."""

from __future__ import annotations

from src.api.cost_plugins.base import get_registry
from src.api.cost_plugins.gemini_sub import GeminiSubCostPlugin
from src.api.request_pipeline import (
    ANTHROPIC_WIRE,
    OPENAI_WIRE,
    _select_wire_format,
)


# ── Plugin contract ────────────────────────────────────────────────────────


def test_plugin_is_unpriced_by_design():
    plugin = GeminiSubCostPlugin()
    assert plugin.get_pricing("gemini-4-neon") is None
    assert plugin.calculate_cost("gemini-4-neon", {"input_tokens": 1000,
                                                  "output_tokens": 500}) is None


def test_preset_selects_the_acp_wire_and_no_http_endpoint():
    """ACP means no URL at all: agy talks to Google, not LCP."""
    preset = GeminiSubCostPlugin().preset or {}
    assert preset["api_base"] == ""
    assert preset["wire"] == "agy_acp"
    assert preset["interactive_only"] is True
    assert "gemini-4-neon" in preset["models"]


def test_the_banned_http_wire_is_not_even_importable():
    """`gemini_oauth` / `wire_codeassist` are NOT ported onto the prod line.

    Reaching Google's Code Assist endpoint with agy's OAuth client is the
    pattern the 2026-12-01 terms still ban. Keeping the modules absent is a
    stronger guarantee than keeping them unused.
    """
    import importlib
    import pytest

    for module in ("src.api.wire_codeassist",
                   "src.api.cost_plugins.gemini_oauth"):
        with pytest.raises(ImportError):
            importlib.import_module(module)
    preset = GeminiSubCostPlugin().preset or {}
    assert preset["wire"] == "agy_acp"


def test_plugin_registers_itself_on_import():
    """Hermetic: a fresh interpreter, so import order in a full run cannot matter."""
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c",
         "from src.api.cost_plugins.base import get_registry;"
         "import src.api.cost_plugins.gemini_sub;"
         "p = get_registry().for_provider('gemini');"
         "print(p.provider_name if p else 'MISSING')"],
        capture_output=True, text=True, cwd=str(repo), timeout=120,
    )
    assert result.stdout.strip() == "gemini", result.stderr[-800:]


def test_component_factory_knows_the_gemini_type():
    from src.api.cost_plugins.base import CostPluginsComponent

    component = CostPluginsComponent()
    factories = component._build_factories(engine=object())
    assert "gemini" in factories
    assert factories["gemini"]().provider_name == "gemini"


# ── Wire selection ─────────────────────────────────────────────────────────


def test_agy_aliases_select_the_acp_wire():
    for wire in ("agy_acp", "agy", "agy-acp", "acp", "antigravity"):
        assert _select_wire_format(
            {"provider": "gemini", "wire": wire}, {"model": "gemini-4-neon"},
        ) == "agy_acp", wire


def test_explicit_overrides_win():
    assert _select_wire_format(
        {"provider": "gemini", "wire": "openai", "base_url": "http://127.0.0.1:9999"},
        {"model": "gemini-4-neon"},
    ) == OPENAI_WIRE


def test_openai_and_anthropic_paths_unchanged():
    assert _select_wire_format(
        {"provider": "p", "base_url": "http://127.0.0.1:8735"}, {"model": "gpt-5.6-luna"},
    ) == OPENAI_WIRE
    assert _select_wire_format(
        {"provider": "p"}, {"model": "claude-opus-4-9"},
    ) == ANTHROPIC_WIRE
