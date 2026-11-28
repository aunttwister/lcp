"""Severity / status capsules on the Alerts page must be one line, one height.

Operator, 2026-11-28: "these capsules need to look better, these look terrible
now".

The defect was geometry, not colour. ``.badge-sev`` was ``display: inline-block``
with no ``white-space: nowrap``, so its 5.19px ``::before`` shape glyph plus a
3.33px right margin (8.5px total) tipped the longer labels onto a second line
inside the ~78px Severity column. Measured on the live DOM before the fix:

    INFO     20px tall, 1 line
    FIRING   22px tall, 1 line
    CRITICAL 37px tall, 2 lines
    WARNING  37px tall, 2 lines
    RESOLVED 37px tall, 2 lines

and the table's row heights were 36 / 37 / 52px, so the rhythm broke on exactly
the rows carrying a longer label. A pill that wraps is not a styling preference:
it is the label being split mid-word, and the row height following it.

These are rendered-markup facts, so they are pinned against the REAL renderer.
A CSS assertion alone cannot see a template that stopped emitting the classes.
"""
from __future__ import annotations

import os
import re

import pytest
from unittest.mock import MagicMock

TEMPLATES = os.path.join(os.path.dirname(__file__), "..", "src", "ui", "templates", "jinja")


@pytest.fixture
def engine(temp_db):
    return temp_db[1]


@pytest.fixture
def cfg():
    c = MagicMock()
    c.providers = {"deepseek": {"api_key_env": "DEEPSEEK_API_KEY",
                                "base_url": "https://api.deepseek.com"}}
    c.profiles = {}
    c.ui = MagicMock()
    c.ui.plugin_header = MagicMock(enabled=False)
    return c


def _page(cfg, engine):
    from src.ui.render import render_page
    return render_page("pages/alerts.html", cfg, engine, active_page="alerts")


def _rules(css: str, selector: str) -> str:
    """Declaration block for a selector, or '' when the page does not declare it."""
    found = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return found[-1] if found else ""


# ── the wrap mechanism ──────────────────────────────────────────────────────

def test_the_pill_cannot_wrap(cfg, engine):
    """``white-space: nowrap`` is the whole fix: without it the glyph prefix
    pushes 'critical' onto a second line and the row grows 36px -> 52px."""
    base = _rules(_page(cfg, engine), ".badge-sev")
    assert base, ".badge-sev is not declared on the page"
    assert "white-space: nowrap" in base
    # inline-flex (not inline-block) so the shape glyph becomes a flex item:
    # an inline-block glyph can still break away from the text.
    assert "inline-flex" in base
    assert "inline-block" not in base


def test_the_glyph_is_not_placed_with_a_margin(cfg, engine):
    """The 8.5px (width + margin-right) prefix was what consumed the column
    budget. As a flex item with ``gap`` the pill's intrinsic width is honest."""
    css = _page(cfg, engine)
    before = _rules(css, ".badge-sev::before")
    assert "content:" in before
    assert "margin-right" not in before
    assert "flex: none" in before or "flex:none" in before


def test_status_pills_carry_no_shape_glyph(cfg, engine):
    """``.badge-sev::before`` applies to EVERY badge, so 'firing' and 'resolved'
    inherited a transparent 5.19px + 3.33px stub: invisible dead space at the
    head of the pill, and the reason the status column looked padded unevenly."""
    css = _page(cfg, engine)
    assert re.search(r"\.badge-firing::before\s*,\s*\.badge-resolved::before\s*\{\s*content:\s*none", css)


# ── one geometry for both columns ───────────────────────────────────────────

def test_every_state_shares_the_capsule_radius(cfg, engine):
    """The house pill radius is 999px (.badge, .chip, .provider-pill). The old
    3px radius made the alerts table the one surface with square-ish pills."""
    base = _rules(_page(cfg, engine), ".badge-sev")
    assert "border-radius: 999px" in base


def test_all_five_states_are_declared(cfg, engine):
    css = _page(cfg, engine)
    for state in ("badge-info", "badge-warning", "badge-critical",
                  "badge-firing", "badge-resolved"):
        assert _rules(css, "." + state), state


def test_severity_colours_come_from_theme_tokens(cfg, engine):
    """Hand-picked hexes drift from the palette; warning/critical/resolved ride
    --amber-fg / --red-fg / --green-fg, which the rest of the app already uses."""
    css = _page(cfg, engine)
    assert "var(--amber-fg)" in _rules(css, ".badge-warning")
    assert "var(--red-fg)" in _rules(css, ".badge-critical")
    assert "var(--green-fg)" in _rules(css, ".badge-resolved")


# ── the labels the renderer actually emits ──────────────────────────────────

def test_the_renderer_emits_both_badge_classes(cfg, engine):
    """A CSS test passes while the page stops applying the class — pin the
    rendered script that builds the rows."""
    html = _page(cfg, engine)
    assert "badge-sev ' + sevClass" in html
    assert "badge-sev ' + statusClass" in html
