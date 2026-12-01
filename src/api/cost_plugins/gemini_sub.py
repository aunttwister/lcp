"""Cost plugin + quick-add preset for the Gemini subscription provider.

The add-provider dropdown is served from the cost-plugin registry, so without a
plugin here a ``gemini`` provider never appears in the UI (same reason
``anthropic.py`` exists). The wire it speaks is the ACP one
(``src/api/wire_agy_acp.py``): LCP is an Agent Client Protocol client and the
official ``agy`` binary owns the sign-in and the network call. ``wire_codeassist.py``
still exists but no preset selects it — reaching Google's endpoint with agy's
OAuth client is the banned pattern.

The plugin only loads when the operator turns ``gemini`` on in Settings, which
also provisions ``agy`` (``src/api/tools/agy_cli.py``).

Interactive only
----------------
Consumer Gemini quota is licensed for a human driving a turn. The pipeline
enforces that with ``wire_agy_acp.assert_interactive``: a caller without
``X-LCP-Interactive: 1`` is refused, not silently served.

Pricing: deliberately NOT declared
----------------------------------
A consumer subscription is flat-rate, so there is no per-token rate to attribute.
The house rule (references/provider-wire-formats-and-plugins.md) is explicit:
leave a callable-but-unpriced model unpriced and report the spend as *not
computable* rather than inventing a number that silently corrupts every cost
report touching it. ``get_pricing()`` therefore returns None and
``calculate_cost()`` returns None; the request path is unaffected. A list-price
"subscription valuation" is a separate, later decision for the operator.
"""

from typing import Optional

from .base import CostPlugin, get_registry

#: Models the plugin claims for this account family. Two claims are separate:
#: this list says "these ids exist on this surface"; ``get_pricing()`` below
#: says "we know what they cost" — and for a flat subscription we do not.
_SUPPORTED_MODELS: list[str] = [
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
]


class GeminiSubCostPlugin(CostPlugin):
    """Cost tracking + preset for a Google AI Pro/Ultra subscription account."""

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def preset(self) -> Optional[dict]:
        return {
            # No api_base: nothing is fetched over HTTP by LCP. The binary runs
            # locally and speaks ACP over stdio; the field stays empty on purpose.
            "api_base": "",
            "models": self.get_supported_models(),
            "wire": "agy_acp",
            # Consumer quota is interactive-only; the pipeline refuses callers
            # that do not mark themselves human-initiated.
            "interactive_only": True,
        }

    def get_supported_models(self) -> list[str]:
        return list(_SUPPORTED_MODELS)

    def get_pricing(self, model: str) -> Optional[dict]:
        """None: a flat subscription has no sourced per-token rate."""
        return None

    def calculate_cost(self, model: str, usage: dict) -> Optional[float]:
        """None: spend on this provider is not computable from token counts."""
        return None


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(GeminiSubCostPlugin())
