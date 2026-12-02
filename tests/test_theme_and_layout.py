"""The dark control-room look, the Theme option (dark / light / auto), and that nothing the page needs was lost in the restyle."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import THEMES, Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

ROOT = Path(__file__).parent.parent
STATIC = ROOT / "ad5x_monitor" / "ffdash" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
CSS = (STATIC / "style.css").read_text(encoding="utf-8")


def page(theme, path="/"):
    s = Settings(mock=True, poll_seconds=60, theme=theme)
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        return c.get(path)


# ---------------------------------------------------------------- the option


def test_the_theme_setting_is_dark_by_default_and_only_accepts_the_three_words():
    assert THEMES == ("dark", "light", "auto") and Settings().theme == "dark"
    assert Settings.from_env({"FF_MOCK": "1"}).theme == "dark"
    for raw, want in (("dark", "dark"), ("light", "light"), ("auto", "auto"), ("LIGHT", "light"), ("  Auto ", "auto"), ("", "dark"),
                      ("blue", "dark"), ('"><script>alert(1)</script>', "dark"), ("light dark", "dark")):
        assert Settings.from_env({"FF_MOCK": "1", "FF_THEME": raw}).theme == want, raw


def test_the_option_is_declared_translated_documented_and_passed_on():
    cfg = yaml.safe_load((ROOT / "ad5x_monitor" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["theme"] == "dark" and cfg["schema"]["theme"] == "list(dark|light|auto)"
    tr = yaml.safe_load((ROOT / "ad5x_monitor" / "translations" / "en.yaml").read_text(encoding="utf-8"))
    assert tr["configuration"]["theme"]["name"] == "Theme" and "Auto" in tr["configuration"]["theme"]["description"]
    assert 'FF_THEME": str(opts.get("theme", "dark")' in (ROOT / "ad5x_monitor" / "run.py").read_text(encoding="utf-8")
    assert "| Theme |" in (ROOT / "ad5x_monitor" / "DOCS.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("theme", ["dark", "light", "auto"])
def test_the_page_arrives_with_its_theme_already_set(theme):
    for path in ("/", "/index.html"):
        r = page(theme, path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
        assert f'<html lang="en" data-theme="{theme}">' in r.text and r.text.count("data-theme=") == 1
        assert "default-src 'none'" in r.headers["content-security-policy"] and r.headers["cache-control"] == "no-store"
        assert 'id="card-spools"' in r.text and "<script src=\"app.js\">" in r.text         # it is the whole page, not a stub


def test_a_value_that_is_not_a_theme_can_never_reach_the_page():
    for bad in ('"><script>alert(1)</script>', "blue", ""):
        r = page(bad)
        assert 'data-theme="dark"' in r.text and "<script>alert" not in r.text and r.text.count("data-theme=") == 1


def test_the_other_files_are_still_served_and_the_read_only_copy_keeps_the_theme():
    s = Settings(mock=True, poll_seconds=60, theme="light")
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        for f, kind in (("/style.css", "text/css"), ("/app.js", "javascript")):
            r = c.get(f)
            assert r.status_code == 200 and kind in r.headers["content-type"], f
    from ffdash.__main__ import read_only_settings
    assert read_only_settings(Settings(theme="auto", ro_port=8788, ro_password="x" * 12)).theme == "auto"


def test_each_theme_has_its_colours_and_dark_is_what_you_get_without_one():
    base = CSS[CSS.index(":root {"): CSS.index(":root[data-theme=\"light\"]")]
    assert "color-scheme: dark" in base and "--bg: #0d1117" in base and "--card: #161b22" in base          # the default is dark
    light = CSS[CSS.index(":root[data-theme=\"light\"]"): CSS.index("@media (prefers-color-scheme: light)")]
    assert "color-scheme: light" in light and "--bg: #f4f5f7" in light
    auto = CSS[CSS.index("@media (prefers-color-scheme: light)"): CSS.index("* { box-sizing")]
    assert ':root[data-theme="auto"]' in auto and "--bg: #f4f5f7" in auto and "color-scheme: light" in auto
    assert "prefers-color-scheme: dark" not in CSS                              # auto never fights the dark default
    for token in ("--bg", "--card", "--text", "--muted", "--line", "--accent", "--accent-text", "--danger", "--ok", "--warn", "--nozzle", "--bed", "--bar", "--field"):
        for block in (base, light, auto):
            assert re.search(rf"{re.escape(token)}:", block), (token, block[:40])           # no theme leaves a colour undefined


# ---------------------------------------------------------------- the new look keeps everything


def test_nothing_the_script_looks_up_went_missing_from_the_page():
    used = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', JS)) | set(re.findall(r'getElementById\("([^"]+)"\)', JS))
    have = set(re.findall(r'\bid="([^"]+)"', HTML)) | set(re.findall(r'\bid: "([^"]+)"', JS))
    assert used and not used - have, sorted(used - have)


def test_every_card_and_dialog_is_still_there_in_a_sensible_order():
    cards = ["h-job", "h-cam", "h-temps", "h-ctl", "h-fil", "h-spools", "h-maint", "h-hist", "h-queue", "h-files", "h-backup"]
    pos = [HTML.index(f'id="{c}"') for c in cards]
    assert pos == sorted(pos)                                                   # job, camera beside it, temperatures, printer, filament, then the rest
    for needle in ('id="login-dlg"', 'id="confirm-dlg"', 'id="toast"', 'id="banner"', 'id="storage-banner"', 'id="card-printer"', 'id="ring"', 'id="ring-fill"',
                   'id="s-remaining"', 'id="s-elapsed"', 'id="s-start"', 'id="s-end"', 'id="s-cost"', 'id="b-pause"', 'id="b-resume"', 'id="b-cancel"', 'id="b-clear"'):
        assert needle in HTML, needle


def test_the_page_has_no_inline_styles_which_the_content_security_policy_would_block():
    assert not re.search(r"\sstyle\s*=", HTML)
    assert "style-src 'self'" in page("dark").headers["content-security-policy"]


def test_the_job_card_and_camera_sit_side_by_side_only_when_there_is_a_camera():
    assert "main:has(#card-cam:not([hidden])) > .job { grid-column: 1 / span 7" in CSS and "> #card-cam { grid-column: 8 / -1" in CSS
    assert re.search(r"main > \.card \{ grid-column: 1 / -1; \}", CSS)           # otherwise every card is full width
    assert "#job-actions .btn:disabled { display: none; }" in CSS


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_ring_and_the_slot_bars_are_worked_out_correctly():
    r = subprocess.run(["node", str(ROOT / "tests/js/ring_check.js"), str(STATIC / "app.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ring ok" in r.stdout
    for needle in ("ringPercent(st, active)", 'setAttribute("stroke-dasharray"', "spoolBar(sp)", "spoolPercent(sp)", 'class: "slot-bar"',
                   'fill.classList.toggle("on", pct > 0)', '$("ring").setAttribute("aria-valuenow", String(Math.round(pct)))'):
        assert needle in JS, needle
