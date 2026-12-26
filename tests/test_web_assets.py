"""
Tests for frontend web assets (HTML, JS, CSS).

Ensures that:
- JavaScript files in `web/` have valid syntax (caught via `node -c`).
- All script tags and stylesheets referenced in `web/index.html` exist on disk.
- JavaScript files do not contain unterminated braces, brackets, or syntax defects.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def test_web_directory_exists():
    assert WEB_DIR.is_dir(), f"web directory missing at {WEB_DIR}"
    assert (WEB_DIR / "index.html").is_file()
    assert (WEB_DIR / "app.js").is_file()


def test_js_syntax():
    """Verify JavaScript syntax of all JS files in web/ using `node -c`."""
    node_bin = shutil.which("node") or shutil.which("nodejs")
    if not node_bin:
        pytest.skip("node.js not installed on PATH, skipping node -c syntax check")

    js_files = list(WEB_DIR.glob("*.js"))
    assert js_files, "No JS files found in web/"

    errors = []
    for js_file in js_files:
        # Don't fail if 3rd-party minified vendor libs have special features
        # but app.js must always be strictly valid.
        res = subprocess.run(
            [node_bin, "-c", str(js_file)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            errors.append(f"{js_file.name}: {res.stderr.strip()}")

    assert not errors, "JavaScript syntax errors found:\n" + "\n".join(errors)


def test_index_html_asset_references():
    """Verify that all /static/ files referenced in index.html actually exist."""
    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")

    import re

    # Match src="/static/..." and href="/static/..."
    refs = re.findall(r'(?:src|href)="/static/([^"?#]+)', index_html)
    assert refs, "Expected static references in index.html"

    missing = []
    for ref in set(refs):
        target = WEB_DIR / ref
        if not target.is_file():
            missing.append(ref)

    assert not missing, f"index.html references non-existent static assets: {missing}"


def test_app_js_basic_sanity():
    """Verify app.js is non-empty and has essential bootstrap components."""
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert len(app_js) > 1000, "web/app.js is unexpectedly small or empty"

    # Ensure crucial event handlers and initialization functions are present
    assert "async function boot()" in app_js
    assert "function connectWs()" in app_js
    assert "function _wakeAndJumpToLatest()" in app_js
    assert "function beginInstantSnapWindow(" in app_js
    assert "applyStatus(" in app_js


def test_protection_tab_assets():
    """Verify primary Protection tab is configured in HTML and JS."""
    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # index.html
    assert 'data-primary="protection"' in index_html, "Missing primary protection tab button in index.html"
    assert 'id="tab-protection"' in index_html, "Missing tab-protection section in index.html"
    assert 'id="tab-protection-badge"' in index_html, "Missing protection badge in index.html"
    assert 'id="protection-devices-container"' in index_html, "Missing protection devices container in index.html"

    # app.js
    assert "'protection'" in app_js, "Missing protection in VALID_TABS in app.js"
    assert "function renderProtectionTab(" in app_js, "Missing renderProtectionTab in app.js"
    assert "function updateProtectionBadge(" in app_js, "Missing updateProtectionBadge in app.js"
    assert "function toggleProtectionValve(" in app_js, "Missing toggleProtectionValve in app.js"


def test_simplified_navigation_and_hq_defaults():
    """Verify simplified Vigie navigation, Jackery context bar, and Hydro-Québec defaults."""
    import cost

    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # Jackery battery context bar & non-blocking Jackery settings card
    assert 'id="jackery-context-bar"' in index_html
    assert 'id="settings-card-jackery"' in index_html
    assert 'data-settings-group="logs"' in index_html
    assert 'data-active-group="schedules"' in index_html
    assert 'id="umb-copy"' not in index_html

    # NILM Kasa bug fix & state translators
    assert "_lastKasaDevices" not in app_js
    assert "function translateThinqState(" in app_js
    assert "function translateDaikinMode(" in app_js
    assert "function toggleHomeMideaPower(" in app_js

    # Hydro-Québec CAD default & US presets hidden in UI
    assert cost.DEFAULT_PLAN["currency"] == "CAD"
    presets = {p["id"]: p for p in cost.list_presets()}
    assert not presets["hq-tarif-d"].get("hidden_ui")
    assert presets["pge-ev2a"].get("hidden_ui") is True


def test_jackery_fleet_selector_and_identity():
    """Verify Jackery fleet switcher, location sync, and active battery identity."""
    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    style_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")

    # HTML markers
    assert 'id="jackery-fleet-strip"' in index_html
    assert 'id="battery-active-name"' in index_html
    assert 'id="battery-active-loc"' in index_html
    assert 'id="dev-location"' in index_html

    # JS helpers & regression guard: applyStatus must update renderDevicePicker
    assert "function selectJackeryDevice(" in app_js
    assert "function ensureJackeryMatchesGlobalLocation(" in app_js
    assert "function renderActiveBatteryIdentity(" in app_js
    apply_idx = app_js.index("function applyStatus(")
    apply_body = app_js[apply_idx:apply_idx + 10000]
    assert "renderDevicePicker(" in apply_body, "applyStatus must call renderDevicePicker"
    assert "renderActiveBatteryIdentity(" in apply_body, "applyStatus must update active battery identity"

    # CSS styles
    assert ".jackery-fleet-strip" in style_css
    assert ".jackery-fleet-card" in style_css
    assert ".battery-card-header" in style_css


def test_wemo_friendly_name_limit_assets():
    """Verify WeMo friendly name inputs enforce the 30-character safety limit."""
    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    assert 'id="wemo-alias" type="text" maxlength="30"' in index_html
    assert "WEMO_MAX_NAME_CHARS = 30" in app_js
    assert "function _validateWemoAliasClient(" in app_js


def test_automation_occupancy_condition_and_scroll_preservation():
    """Verify automation rules support occupancy condition and preserve scroll on toggle."""
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    style_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")

    # Presence / Occupancy condition UI markers
    assert 'value="occupancy"' in app_js
    assert "auto-cond-occupancy-wrap" in app_js
    assert "auto-cond-val-occupancy" in app_js
    assert "auto-cond-occ-loc" in app_js
    assert "auto-cond-occ-source" in app_js
    assert ".auto-cond-occupancy-wrap" in style_css

    # Scroll preservation on rule toggle (in-place update, no loadAutomation wipe)
    assert "auto-toggle-label" in app_js
    assert "loadRules({ silent: true })" in app_js
    render_idx = app_js.index("function renderAutomationRules(")
    toggle_idx = app_js.index("list.querySelectorAll('[data-toggle]')", render_idx)
    toggle_block = app_js[toggle_idx:toggle_idx + 1400]
    assert "loadAutomation()" not in toggle_block, "Toggling a rule must update in-place without calling loadAutomation()"
    assert "classList.toggle('disabled'" in toggle_block
