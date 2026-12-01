"""CSV export and the 7/30-day summary of the print history."""
import csv
import io
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.export import COLUMNS, prints_csv, safe_text  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import DataStore, period_summary  # noqa: E402

ROOT = Path(__file__).parent.parent
DAY = 86400
NOW = 1_800_000_000


def rec(file="a.gcode", ended=NOW - 100, result="finished", duration=3600, grams=10.0, **kw):
    return {"file": file, "ended": ended, "started": ended - duration, "result": result, "duration_s": duration, "filament_g": grams, **kw}


def parse(text):
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text[1:])))


# ---------------------------------------------------------------- the CSV


def test_columns_rows_and_formatting():
    rows = parse(prints_csv([rec("benchy.gcode", ended=1_800_000_000, duration=5400, grams=21.46, filament_cost=1.234, energy_cost=0.1, error_code="")]))
    assert rows[0] == list(COLUMNS)
    assert rows[1] == ["2027-01-15T06:30:00Z", "2027-01-15T08:00:00Z", "benchy.gcode", "finished", "90.0", "21.5", "1.23", "0.1", "1.33", ""]
    assert prints_csv([]) == "﻿" + ",".join(COLUMNS) + "\r\n"                         # an empty history is just the header
    assert "\r\n" in prints_csv([rec()]) and prints_csv([rec()]).startswith("﻿")


@pytest.mark.parametrize("name", ["=HYPERLINK(\"http://evil\",\"x\")", "+1+1", "-2+3", "@SUM(A1)", "\t=1", "\r=1", "=cmd|' /C calc'!A0"])
def test_cells_that_a_spreadsheet_would_run_as_formulas_are_made_harmless(name):
    row = parse(prints_csv([rec(name, error_code=name)]))[1]
    assert row[2] == "'" + name and row[9] == "'" + name                                     # file and error code
    assert not row[2].startswith(("=", "+", "-", "@", "\t", "\r"))


def test_awkward_but_harmless_names_survive_unchanged():
    names = ['a,b.gcode', 'say "hi".gcode', "two\nlines.gcode", "ünï £.3mf", "has;semi.gcode", "x'y.gcode", "normal.gcode", "a=b.gcode", "1-2.gcode"]
    got = [r[2] for r in parse(prints_csv([rec(n) for n in names]))[1:]]
    assert got == names                                                                      # commas, quotes, newlines are quoted, not damaged
    assert safe_text(None) == "" and safe_text(5) == "5" and safe_text("-") == "'-"


def test_odd_records_never_break_the_export():
    odd = [{}, {"file": None}, {"file": 5, "duration_s": "long", "filament_g": None, "ended": "yesterday"},
           {"duration_s": float("nan"), "filament_cost": True, "energy_cost": [1], "ended": float("inf")}, {"ended": 10 ** 30}, {"ended": -5}]
    rows = parse(prints_csv(odd))
    assert len(rows) == len(odd) + 1 and all(len(r) == len(COLUMNS) for r in rows)
    assert rows[1][1] == "" and rows[3][4] == "0.0" and rows[4][8] == "0.0"                  # unusable numbers become empty or zero


# ---------------------------------------------------------------- the summary


def test_periods_include_their_boundary_and_exclude_older_prints():
    recs = [rec("edge7", ended=NOW - 7 * DAY), rec("just_outside", ended=NOW - 7 * DAY - 1), rec("edge30", ended=NOW - 30 * DAY),
            rec("old", ended=NOW - 31 * DAY), rec("recent", ended=NOW - 60)]
    s = DataStore(None)
    for r in recs:
        s.add_print(r)
    out = s.summary(now=NOW)
    assert out["week"]["count"] == 2 and out["month"]["count"] == 4


def test_totals_are_summed_by_result_hours_grams_and_cost():
    recs = [rec(ended=NOW - 10, duration=7200, grams=100.0, filament_cost=2.0, energy_cost=0.25),
            rec(ended=NOW - 20, result="cancelled", duration=1800, grams=20.5, filament_cost=0.41),
            rec(ended=NOW - 30, result="failed", duration=1800, grams=5.0),
            rec(ended=NOW - 40, duration=3600, grams=10.0)]
    p = period_summary(recs, NOW - DAY)
    assert p == {"count": 4, "finished": 2, "cancelled": 1, "failed": 1, "hours": 4.0, "filament_g": 135.5, "cost": 2.66}


def test_bad_records_and_empty_history_give_zeros_not_errors():
    zero = {"count": 0, "finished": 0, "cancelled": 0, "failed": 0, "hours": 0.0, "filament_g": 0.0, "cost": 0.0}
    assert period_summary([], 0) == zero == DataStore(None).summary(now=NOW)["week"]
    junk = [{}, {"ended": "x"}, {"ended": None}, {"ended": True}, {"ended": float("nan")}, {"ended": NOW - 5, "duration_s": "long", "filament_g": [1], "result": 7}]
    p = period_summary(junk, NOW - DAY)
    assert p["count"] == 1 and p["hours"] == 0 and p["filament_g"] == 0 and p["finished"] == 0


# ---------------------------------------------------------------- the API and the page


def client(read_only=False):
    s = Settings(mock=True, poll_seconds=60, read_only=read_only)
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_the_export_is_a_download_with_the_right_headers_and_content():
    c, b = client()
    import time
    now = time.time()
    b._store.add_print(rec("first.gcode", ended=now - 7200, filament_cost=1.5))
    b._store.add_print(rec("=evil().gcode", ended=now - 3600, result="failed", error_code="E7"))
    with c:
        r = c.get("/api/prints/export.csv")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert r.headers["content-disposition"] == 'attachment; filename="ad5x-prints.csv"' and r.headers["cache-control"] == "no-store"
        rows = parse(r.text)
        assert [x[2] for x in rows[1:]] == ["first.gcode", "'=evil().gcode"] and rows[2][3] == "failed" and rows[2][9] == "E7"
        s = c.get("/api/prints/summary").json()
        assert s["week"]["count"] == 2 and s["week"]["failed"] == 1 and s["month"]["cost"] == 1.5
    ro, rb = client(read_only=True)
    with ro:
        assert ro.get("/api/prints/export.csv").status_code == 200 and ro.get("/api/prints/summary").status_code == 200      # reading is allowed


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_formats_the_period_lines():
    r = subprocess.run(["node", str(ROOT / "tests/js/period_check.js"), str(ROOT / "ad5x_monitor/ffdash/static/app.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "period lines ok" in r.stdout


def test_the_history_card_has_the_export_link_and_the_period_lines():
    html = (ROOT / "ad5x_monitor/ffdash/static/index.html").read_text(encoding="utf-8")
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    assert 'id="hist-export" href="api/prints/export.csv" download="ad5x-prints.csv"' in html and 'id="hist-periods"' in html
    assert "loadPeriods()" in js and "api/prints/summary" in js and '"Last 7 days"' in js and '"Last 30 days"' in js
