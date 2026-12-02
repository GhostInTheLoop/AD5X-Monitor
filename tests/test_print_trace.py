"""The temperatures during a print are kept with it, so a past print's graph can be looked at later."""
import asyncio
import json
import sys
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import TRACE_EVERY, TRACE_MAX, JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import TRACES_KEPT, DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "ad5x_monitor" / "ffdash" / "static" / "app.js"
T0 = 1_800_000_000


def st(state, t, nozzle=200.0, nt=210.0, bed=60.0, bt=60.0, **kw):
    return {"state": state, "updated_at": T0 + t, "file": "part.gcode", "name": "Shop", "progress": 10.0, "layer": 5, "total_layers": 100,
            "elapsed_s": t, "remaining_s": 1000, "error_code": "", "filament": {"weight_g": 8.0}, "station": None,
            "temps": {"nozzle": {"current": nozzle, "target": nt}, "bed": {"current": bed, "target": bt}, "chamber": None}, **kw}


class Capture(Notifier):
    def __init__(self):
        super().__init__("http://x/y")

    async def send(self, event):
        return True


def run_print(tr, start, count, step=2, end="completed"):
    tr.process(st("ready", start - 5))
    for i in range(count):
        tr.process(st("printing", start + i * step, nozzle=200 + i * 0.1))
    tr.process(st(end, start + count * step + 1))


# ---------------------------------------------------------------- sampling while printing


def test_a_sample_is_kept_every_30_seconds_and_saved_when_the_print_ends():
    async def go():
        ds = DataStore(None)
        tr = JobTracker(Capture(), ds)
        run_print(tr, 100, 100)                                                   # 200 s of two-second updates
        await asyncio.sleep(0.02)
        rec = ds.all_prints()[-1]
        samples = ds.load_trace(rec["ended"])
        assert samples is not None and 6 <= len(samples) <= 8
        assert all(b[0] - a[0] >= TRACE_EVERY for a, b in zip(samples, samples[1:]))
        assert samples[0] == [T0 + 100, 200.0, 210.0, 60.0, 60.0] and ds.has_trace(rec["ended"])
        assert [s[0] - T0 for s in samples][:4] == [100, 130, 160, 190]               # exactly 30 s apart when the updates allow it
        assert tr.trace == []                                                     # the next print starts from nothing
    asyncio.run(go())


def test_each_print_has_its_own_graph_and_nothing_leaks_between_them():
    async def go():
        ds = DataStore(None)
        tr = JobTracker(Capture(), ds)
        run_print(tr, 100, 60, end="cancelled")
        await asyncio.sleep(1.1)                                                  # a print is never recorded as ending in the same second as the last
        run_print(tr, 5000, 60)
        await asyncio.sleep(0.02)
        a, b = ds.all_prints()[-2:]
        ta, tb = ds.load_trace(a["ended"]), ds.load_trace(b["ended"])
        assert ta and tb and ta[-1][0] < T0 + 5000 <= tb[0][0]                    # the second graph holds none of the first print's samples
    asyncio.run(go())


def test_a_print_that_ended_without_a_recorded_end_does_not_leak_into_the_next():
    async def go():
        ds = DataStore(None)
        tr = JobTracker(Capture(), ds)
        tr.process(st("ready", 0))
        for i in range(5):
            tr.process(st("printing", 10 + i * 40))
        tr.process(st("ready", 300))                                              # the job just vanished: no finished/cancelled/failed event
        assert tr.trace                                                           # (its samples are still waiting)
        tr.process(st("printing", 9000))
        assert [s[0] for s in tr.trace] == [T0 + 9000]                            # the new print starts a clean graph
    asyncio.run(go())


def test_only_running_states_count_and_odd_numbers_are_skipped():
    async def go():
        ds = DataStore(None)
        tr = JobTracker(Capture(), ds)
        tr.process(st("ready", 0))
        for t in (10, 50, 90, 130):
            tr.process(st("ready", t))                                            # not a print: no samples
        assert tr.trace == []
        tr.process(st("printing", 200))
        tr.process(st("printing", 300, nozzle=None))                              # a missing temperature
        tr.process(st("printing", 400, nozzle=True))
        bare = st("printing", 500); bare["temps"] = None
        tr.process(bare)
        tr.process(st("printing", 600, nt=None))                                  # a missing target counts as "off" (0), which is true
        assert [s[0] for s in tr.trace] == [T0 + 200, T0 + 600] and tr.trace[1][2] == 0
        tr.process(st("completed", 700))
        await asyncio.sleep(0.02)
        assert ds.all_prints()[-1]["result"] == "finished" and ds.load_trace(ds.all_prints()[-1]["ended"]) is None      # 2 samples: too few for a graph
    asyncio.run(go())


def test_a_very_long_print_is_thinned_not_cut_off():
    async def go():
        tr = JobTracker(Capture(), DataStore(None))
        tr.process(st("ready", 0))
        for i in range(TRACE_MAX + 50):
            tr.process(st("printing", 10 + i * 31))
        assert len(tr.trace) <= TRACE_MAX and tr.trace[0][0] == T0 + 10                       # it still begins at the start
        assert tr.trace[-1][0] >= T0 + 10 + (TRACE_MAX + 40) * 31                             # ...and reaches (nearly) the latest update
        assert len(tr.trace) > TRACE_MAX // 2 - 5                                             # thinned by half, not emptied
    asyncio.run(go())


# ---------------------------------------------------------------- the store


def good(n=5, t0=T0):
    return [[t0 + i * 30, 200.0, 210.0, 60.0, 60.0] for i in range(n)]


def test_the_store_round_trips_a_trace_and_rejects_junk(tmp_path):
    ds = DataStore(tmp_path)
    assert ds.save_trace(T0, good()) and ds.has_trace(T0) and ds.load_trace(T0) == good()
    assert (tmp_path / "traces" / f"{T0}.json").stat().st_mode & 0o777 == 0o600
    assert not ds.save_trace(T0 + 1, good(2))                                    # too short to draw
    assert not ds.save_trace("x", good()) and not ds.save_trace(True, good()) and not ds.save_trace(0, good()) and not ds.save_trace(-5, good())
    assert not ds.save_trace(T0 + 2, "nope") and not ds.save_trace(T0 + 2, None) and not ds.save_trace(T0 + 2, [[1, 2]] * 9)
    junk = [[T0, 1, 2, 3, 4], [T0 - 5, 1, 2, 3, 4], [T0 + 30, float("nan"), 2, 3, 4], [T0 + 60, True, 2, 3, 4], [T0 + 90, 5000, 2, 3, 4],
            [T0 + 120, "x", 2, 3, 4], [T0 + 150, float("inf"), 2, 3, 4], "s", None, [T0 + 180, 1, 2, 3, 4], [T0 + 210, 1, 2, 3, 4]]
    assert [s[0] for s in DataStore.clean_trace(junk)] == [T0, T0 + 180, T0 + 210]       # out of order, non-finite, absurd and malformed samples dropped
    assert ds.load_trace(T0 + 99) is None and not ds.has_trace(T0 + 99) and ds.load_trace("x") is None


def test_a_corrupt_trace_file_reads_as_no_graph(tmp_path):
    ds = DataStore(tmp_path)
    ds.save_trace(T0, good())
    (tmp_path / "traces" / f"{T0}.json").write_text("{not json")
    assert ds.load_trace(T0) is None
    (tmp_path / "traces" / f"{T0}.json").write_text(json.dumps({"a": 1}))
    assert ds.load_trace(T0) == []


def test_only_the_newest_traces_are_kept_and_clearing_the_history_removes_them(tmp_path):
    import os
    ds = DataStore(tmp_path)
    for i in range(TRACES_KEPT + 5):
        ds.save_trace(T0 + i, good(t0=T0 + i * 1000))
        os.utime(tmp_path / "traces" / f"{T0 + i}.json", (1_000_000_000 + i, 1_000_000_000 + i))      # in the past, so the newest write is newest
    files = sorted(p.name for p in (tmp_path / "traces").glob("*.json"))
    assert len(files) == TRACES_KEPT and f"{T0 + TRACES_KEPT + 4}.json" in files and f"{T0}.json" not in files
    ds.clear_prints()
    assert not list((tmp_path / "traces").glob("*.json"))
    mem = DataStore(None)
    for i in range(15):
        mem.save_trace(T0 + i, good())
    assert not mem.has_trace(T0) and mem.has_trace(T0 + 14)                       # memory mode keeps a few
    mem.clear_prints()
    assert not mem.has_trace(T0 + 14)


# ---------------------------------------------------------------- the API and the page


def test_the_api_serves_a_trace_and_flags_prints_that_have_one(tmp_path):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path))
    b = MockBackend(s)
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        for ts in (T0, T0 + 5000):
            b.store.add_print({"ended": ts, "started": ts - 100, "file": "a.3mf", "result": "finished", "duration_s": 100, "progress": 100, "filament_g": 1})
        b.store.save_trace(T0, good())
        items = {i["ended"]: i for i in c.get("/api/prints").json()["items"]}
        assert items[T0]["trace"] is True and items[T0 + 5000]["trace"] is False
        r = c.get(f"/api/prints/trace/{T0}")
        assert r.status_code == 200 and r.json() == {"samples": good()}
        assert c.get(f"/api/prints/trace/{T0 + 5000}").status_code == 404
        (tmp_path / "traces" / f"{T0 + 5000}.json").write_text('{"a": 1}')            # a file that is not a list of samples: nothing to draw
        assert c.get(f"/api/prints/trace/{T0 + 5000}").status_code == 404
        assert c.get("/api/prints/trace/abc").status_code == 422
        assert c.get("/api/prints/trace/-1").status_code == 404


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_draws_a_saved_graph_from_the_history_row():
    r = subprocess.run(["node", str(ROOT / "tests/js/trace_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "trace ok" in r.stdout
    js = APP_JS.read_text(encoding="utf-8")
    for needle in ("r.trace ?", 'text: "Temperatures"', "toggleTrace(e.currentTarget.closest", "api/prints/trace/", "drawChart(tracePoints(d.samples), cv, { gap: 600"):
        assert needle in js, needle
