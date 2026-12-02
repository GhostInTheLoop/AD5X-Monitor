"""The estimated price shown on each file in the printer's list."""
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ffdash.backend import MockBackend
from ffdash.config import Settings
from ffdash.server import create_app

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "ad5x_monitor/ffdash/static/app.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_estimate_logic_in_the_page():
    r = subprocess.run(["node", str(ROOT / "tests/js/file_cost_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "all cases ok" in r.stdout


def test_the_page_uses_the_estimate_in_the_file_list_and_refreshes_it_when_spools_load():
    js = APP_JS.read_text(encoding="utf-8")
    assert "fileMeta(f)" in js and "~${money(cost)}" in js and "state.fileRows" in js
    spools_fn = js[js.index("async function loadSpools"):]
    assert "refreshFileCosts()" in spools_fn[: spools_fn.index("\n}\n")]          # so a spool price edit updates the list at once


def test_the_page_is_told_the_electricity_figures():
    s = Settings(mock=True, poll_seconds=60, kwh_price=0.28, printer_watts=150)
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        assert c.get("/api/config").json()["energy"] == {"kwh_price": 0.28, "watts": 150}


def test_the_job_card_shows_the_running_print_cost_and_the_status_carries_the_chosen_slots():
    html = (ROOT / "ad5x_monitor/ffdash/static/index.html").read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    assert 'id="s-cost" class="sub"' in html and html.index('id="s-progress"') < html.index('id="s-cost"')                 # the cost line follows the progress ring and the numbers beside it
    assert "runningCost(st)" in js and "Est. cost ~${money(rc)}" in js

    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    b.state = "printing"
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        assert "plan_slots" not in c.get("/api/status").json()
        b.spools.set_plan(c.get("/api/status").json()["file"], [{"slot": 2, "grams": 5, "tool": 0}, {"slot": 1, "grams": 5, "tool": 1}])
        b.spools.bind(c.get("/api/status").json()["file"])
        assert c.get("/api/status").json()["plan_slots"] == {"0": 2, "1": 1}
        b.file = "another.gcode"                                                           # a different file is printing now
        assert "plan_slots" not in c.get("/api/status").json()
