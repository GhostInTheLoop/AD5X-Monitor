"""Print again from history: the slot mapping used is remembered and offered again."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.spools import SpoolStore  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "ad5x_monitor/ffdash/static/app.js"
H = {"X-FF-Request": "1"}
T = 1_800_000_000


def loaded_store():
    s = SpoolStore(None)
    for slot in (1, 2):
        sp = s.create({"material": "PLA", "initial_g": 1000}, now=T)
        s.load_into(sp["id"], slot)
    return s


def test_the_plan_remembers_which_colour_went_to_which_slot():
    s = loaded_store()
    s.set_plan("a.3mf", [{"slot": 2, "grams": 10, "tool": 0}, {"slot": 1, "grams": 5, "tool": 1}], now=T)
    assert [(t["tool"], t["slot"]) for t in s.plan["tools"]] == [(0, 2), (1, 1)]
    s.set_plan("a.3mf", [{"slot": 1, "grams": 1, "tool": 9}, {"slot": 2, "grams": 1, "tool": True}, {"slot": 3, "grams": 1, "tool": "0"},
                         {"slot": 4, "grams": 1}, {"slot": 1, "grams": 1, "tool": -1}], now=T)
    assert all("tool" not in t for t in s.plan["tools"]) and len(s.plan["tools"]) == 5       # bad tool ids are dropped, the plan itself is kept


def test_ending_a_print_reports_the_mapping_it_used():
    s = loaded_store()
    s.set_plan("a.3mf", [{"slot": 2, "grams": 10, "tool": 0}, {"slot": 1, "grams": 5, "tool": 1}], now=T)
    s.bind("a.3mf", now=T + 1)
    r = s.apply_end("finished", 100, 15, 1, "a.3mf", now=T + 60)
    assert r["mapping"] == {"0": 2, "1": 1}
    r2 = s.apply_end("finished", 100, 15, 1, "b.gcode", now=T + 120)                           # a print with no plan
    assert r2["mapping"] == {}


def run_job(tracker, file):
    base = {"connected": True, "file": file, "updated_at": T, "name": "AD5X", "station": {"current_slot": 1, "slots": []}}
    for state, progress in (("ready", 0), ("printing", 5), ("printing", 60), ("completed", 100)):
        tracker.process({**base, "state": state, "progress": progress, "elapsed_s": 60 + progress, "filament": {"weight_g": 15.0}})


def test_the_history_entry_keeps_the_mapping_only_when_there_was_one():
    s = loaded_store()
    store = DataStore(None)
    tracker = JobTracker(Notifier(""), store, spools=s)
    s.set_plan("a.3mf", [{"slot": 2, "grams": 10, "tool": 0}, {"slot": 1, "grams": 5, "tool": 1}], now=T)
    s.plan["t"] = __import__("time").time()
    run_job(tracker, "a.3mf")
    run_job(tracker, "plain.gcode")
    items = {r["file"]: r for r in store.prints()["items"]}
    assert items["a.3mf"]["mapping"] == {"0": 2, "1": 1} and "mapping" not in items["plain.gcode"]


def test_starting_a_print_from_the_panel_records_the_colour_for_each_slot():
    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    b.state = "ready"
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        r = c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"0": 2, "1": 1}}, headers=H)
        assert r.status_code == 200
        assert {(t["tool"], t["slot"]) for t in b.spools.plan["tools"]} == {(0, 2), (1, 1)}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_preselects_last_times_slots_only_when_they_still_hold_filament():
    r = subprocess.run(["node", str(ROOT / "tests/js/preset_slot_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "preset slot ok" in r.stdout


def test_the_history_row_offers_print_again():
    js = APP_JS.read_text(encoding="utf-8")
    for needle in ('text: "Print again"', "printAgain(r)", "startPrintFlow(file, r.mapping || null)", "no longer on the printer", "presetSlot(t, slots, preset) ?? t.slot_id"):
        assert needle in js, needle
    assert "control-only" in js[js.index('text: "Print again"') - 80: js.index('text: "Print again"')]        # hidden in read-only mode


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_dialogs_warn_when_a_spool_cannot_cover_everything_sent_to_its_slot():
    r = subprocess.run(["node", str(ROOT / "tests/js/shortfall_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "shortfall ok" in r.stdout
    js = APP_JS.read_text(encoding="utf-8")
    assert "Not enough filament: slot" in js and "shortfalls(items.map" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_says_how_accurate_the_printers_estimate_is_and_when_it_will_probably_end():
    r = subprocess.run(["node", str(ROOT / "tests/js/accuracy_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "accuracy ok" in r.stdout
    js = APP_JS.read_text(encoding="utf-8")
    for needle in ("accuracyLine(state.accuracy)", "adjustedEnd(st.updated_at", "at your usual pace", "(est. ${fmtDur(r.estimated_s)})"):
        assert needle in js, needle
