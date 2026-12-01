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
    """Cost tracking + preset for a Google AI Pro/Ultra subscription account.

    Conceptually different from commandcode/opencode/deepseek: there is no HTTP
    API to hold a key for. The provider IS a Google sign-in held by the official
    ``agy`` binary, which LCP drives over stdio ACP. Consequences, all measured:

    - ``api_base`` is empty ON PURPOSE. Every "give it a URL" affordance
      (Test/Discover demanding api_base) was a category error, fixed 2026-12-01
      by making the server go plugin-first for such providers.
    - Model discovery is ``agy models`` run under THIS provider's credential
      identity (``discover_models_local``) — no network request leaves the
      binary, and each subscription sees only its own account's catalog.
    - A "connection test" is: binary installed + token verifies
      (``probe_connection``).
    - Identity is per PROVIDER NAME, so a second subscription is a second
      provider row with its own sign-in, not a shared account.
    """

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
            # The TYPE the form must select. Without it the add-provider form
            # fell back to no type, the row saved untyped, and the Test button
            # then took the HTTP path for a provider that has no HTTP surface.
            "type": "gemini",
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

    # ── the two plugin-backed surfaces the UI needs (no api_base exists) ────

    def _identity(self) -> str:
        """The credential identity this plugin instance is bound to.

        A plugin bound to a provider NAME (gemini-sub, gemini-sub2, ... via
        ``bind_provider``) is scoped to that name's isolated agy HOME; the
        catalogue-level instance (registered as ``gemini``) has no identity and
        reports not-signed-in rather than guessing.
        """
        name = (self.provider or "").strip()
        # The catalogue-level instance serves the vendor name ("gemini"), which
        # is not a configured provider and owns no credential identity.
        return "" if name == self.provider_name else name

    def probe_connection(self) -> dict:
        """'Test connection' for a subscription: binary + token, no HTTP.

        Returns the shape the Test button already renders (``ok``/``model`` or
        ``error``), so the UI needs no special case for this provider type.
        """
        from ..tools import agy_cli, agy_identity
        ident = self._identity()
        st = agy_identity.status_for(ident) if ident else agy_cli.status().as_dict()
        if not st.get("installed"):
            return {"ok": False,
                    "error": "agy is not installed for this provider — switch the gemini plugin on, then complete the Google sign-in"}
        signed = (agy_identity.signed_in_for(ident) if ident
                  else agy_cli.signed_in())
        if not signed:
            return {"ok": False,
                    "error": "not signed in — reopen Settings → Vendor plugins and finish the Google sign-in"}
        return {"ok": True, "model": "agy (subscription, no HTTP probe)",
                "identity": ident or "shared", "version": st.get("version") or ""}

    def discover_models_local(self) -> Optional[list[dict]]:
        """The live catalog `agy models` prints under THIS provider's sign-in.

        None → the caller falls back (and for a subscription there is no
        meaningful fallback: a signed-out provider must NOT be answered from
        the plugin's static list, because that would offer models the account
        may not serve).
        """
        from ..tools import agy_identity
        ident = self._identity()
        if not ident:
            return None
        return agy_identity.models_for(ident)


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(GeminiSubCostPlugin())
