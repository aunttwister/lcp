"""A one-step chain must be walked ONCE, and the chain order must survive routing.

Two defects found by the 2026-11-26 live-fire that no existing test caught:

1. A chain of ONE step was attempted TWICE against the same provider. ``_build_chain_for_model``
   builds the target step with the registry's provider-side spelling and then re-emitted the
   profile's own step as a fallback, because the fallback dedup compared RAW model strings
   (``GLM-5.3-Flash-EXL3`` vs ``glm-5.3-flash-exl3``). Every routed request doubled its load
   on the engine — the exact amplification the storm fix exists to prevent.

2. The same bug reordered a two-step chain. Measured on prod's own router 2026-11-26:
   ``l1`` declares ``[local-sparks, commandcode]`` but was built as
   ``[local-sparks, commandcode, local-sparks]`` — so a failed local step fell through to the
   PAID provider and then back to local-sparks again. A duplicate provider step is not merely
   wasteful, it defeats the operator's declared fallback order.

The registry is stubbed here on purpose: the defect is a comparison of two spellings, so the
test pins the LOGIC (dedup on the logical model, not the raw string) rather than depending on
whatever the live registry happens to contain.
"""
from unittest.mock import patch

import pytest

import src.api.router as router_mod
from src.api.router import CapabilityRouter

# The two spellings prod uses for the same model: the chain carries the registry's
# provider-side form, the target step carries the logical form. They differ ONLY by case,
# which is enough for a raw-string comparison to miss the match.
CHAIN_SPELLING = "GLM-5.3-Flash-EXL3"
LOGICAL = "glm-5.3-flash"


@pytest.fixture
def router(tmp_path):
    r = CapabilityRouter(db_path=str(tmp_path / "costs.db"))
    return r


@pytest.fixture(autouse=True)
def _registry_spellings():
    """Emulate the registry: both spellings resolve to one logical model, and the
    provider-side form comes back lowercase — the exact asymmetry that caused the bug."""
    def _logical(model, db_path=None):
        if model.lower().startswith("glm-5.3"):
            return LOGICAL
        return model

    def _provider(logical, provider, db_path=None):
        if logical == LOGICAL and provider == "local-sparks":
            return "glm-5.3-flash-exl3"
        return logical

    with patch.object(router_mod, "logical_model_name", _logical), \
         patch.object(router_mod, "provider_model_name", _provider):
        yield


class TestOneStepChainStaysOneStep:
    def test_single_step_is_not_duplicated(self, router):
        chain = [{"provider": "local-sparks", "model": CHAIN_SPELLING}]
        out = router._build_chain_for_model(chain, LOGICAL)
        assert [s["provider"] for s in out] == ["local-sparks"], (
            f"a one-step chain must be attempted once, got {out}")

    def test_two_step_chain_keeps_order_and_no_duplicate(self, router):
        chain = [
            {"provider": "local-sparks", "model": CHAIN_SPELLING},
            {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"},
        ]
        out = router._build_chain_for_model(chain, LOGICAL)
        providers = [s["provider"] for s in out]
        assert providers == ["local-sparks", "commandcode"], (
            "a failed local step must fall to commandcode ONCE and never return to "
            f"local-sparks; got {providers}")

    def test_real_fallback_provider_is_still_kept(self, router):
        chain = [
            {"provider": "local-sparks", "model": CHAIN_SPELLING},
            {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"},
        ]
        out = router._build_chain_for_model(chain, LOGICAL)
        assert "commandcode" in [s["provider"] for s in out], (
            "dedup must never delete a genuine fallback")

    def test_target_step_uses_the_provider_side_spelling(self, router):
        chain = [{"provider": "local-sparks", "model": CHAIN_SPELLING}]
        out = router._build_chain_for_model(chain, LOGICAL)
        assert out[0]["model"] == "glm-5.3-flash-exl3"
