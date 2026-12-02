"""How accurate the printer's own time estimate is: noted at the start of a print, stored with it, summarised."""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.events import JobEvents, Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import ACCURACY_PRINTS, DataStore, accuracy  # noqa: E402

T0 = 1_800_000_000


def st(state="printing", t=0, progress=1.0, elapsed=60, remaining=3540, **kw):
    return {"state": state, "updated_at": T0 + t, "file": "part.gcode", "name": "Shop", "progress": progress, "layer": 5, "total_layers": 100,
            "elapsed_s": elapsed, "remaining_s": remaining, "error_code": "", "filament": {"weight_g": 8.0}, "temps": None, "station": None, **kw}


def run(ev, updates):
    out = []
    for u in updates:
        out += ev.feed(u)
    return out


def finished(ev):
    return next(e for e in ev if e["event"] == "finished")


# ---------------------------------------------------------------- noting the estimate


def test_the_estimate_is_noted_early_in_the_print_and_comes_out_with_the_finished_event():
    j = JobEvents()
    out = run(j, [st("ready", 0, elapsed=0, remaining=None), st("printing", 10, progress=0.5, elapsed=30, remaining=3570),
                  st("printing", 100, progress=2.0, elapsed=120, remaining=3700),            # still early, but the first figure is the one kept
                  st("printing", 400, progress=10, elapsed=420, remaining=3200), st("completed", 4200, progress=100, elapsed=4100, remaining=None)])
    assert finished(out)["estimated_s"] == 3600                                  # 30 + 3570, from the first update, not the later ones


def test_no_estimate_when_the_print_was_already_well_under_way_or_the_numbers_are_missing():
    j = JobEvents()
    out = run(j, [st("ready", 0, elapsed=0, remaining=None), st("printing", 10, progress=40, elapsed=2000, remaining=3000),
                  st("completed", 4200, progress=100, elapsed=4100, remaining=None)])
    assert "estimated_s" not in finished(out)                                    # 40% in: that is no longer the start-of-print estimate
    k = JobEvents()
    out = run(k, [st("ready", 0), st("printing", 10, remaining=None), st("printing", 20, remaining=0), st("printing", 30, elapsed=None, remaining=100),
                  st("printing", 40, progress=None), st("printing", 50, remaining=True), st("completed", 60)])
    assert "estimated_s" not in finished(out)
    late = JobEvents()                                                           # the add-on started while a print was well under way
    out = run(late, [st("printing", 0, progress=40, elapsed=2000, remaining=3000), st("completed", 60)])
    assert "estimated_s" not in [k for e in out for k in e]
    early = JobEvents()                                                          # ...or only just after it began: that estimate is still good
    out = run(early, [st("printing", 0, progress=1.0, elapsed=60, remaining=540), st("completed", 60)])
    assert out == [] or all(e.get("estimated_s") in (None, 600) for e in out)
    assert early.estimate_s == 600


def test_each_print_has_its_own_estimate():
    j = JobEvents()
    run(j, [st("ready", 0, elapsed=0, remaining=None), st("printing", 10, elapsed=10, remaining=1000)])
    a = finished(run(j, [st("completed", 20)]))
    assert a["estimated_s"] == 1010
    out = run(j, [st("ready", 30, elapsed=0, remaining=None), st("printing", 40, elapsed=20, remaining=5000), st("completed", 50)])
    assert finished(out)["estimated_s"] == 5020                                  # not the previous print's


class Capture(Notifier):
    def __init__(self):
        super().__init__("http://x/y")
        self.sent = []

    async def send(self, event):
        self.sent.append(event)
        return True


def test_the_print_record_stores_the_estimate():
    async def go():
        ds = DataStore(None)
        tr = JobTracker(Capture(), ds)
        for u in [st("ready", 0, elapsed=0, remaining=None), st("printing", 10, elapsed=10, remaining=990), st("completed", 1200, elapsed=1150, progress=100)]:
            tr.process(u)
        await asyncio.sleep(0.05)
        rec = ds.all_prints()[-1]
        assert rec["estimated_s"] == 1000 and rec["duration_s"] == 1150 and rec["result"] == "finished"
    asyncio.run(go())


# ---------------------------------------------------------------- the accuracy figure


def rec(est, dur, result="finished"):
    return {"ended": T0, "result": result, "estimated_s": est, "duration_s": dur}


def test_the_ratio_is_the_median_of_actual_over_estimated_for_finished_prints():
    assert accuracy([]) == {"count": 0, "ratio": None}
    assert accuracy([rec(3600, 3960)]) == {"count": 1, "ratio": 1.1}
    assert accuracy([rec(1000, 1000), rec(1000, 1200), rec(1000, 3000)]) == {"count": 3, "ratio": 1.2}     # the odd one out does not drag it
    assert accuracy([rec(1000, 1000), rec(1000, 1200)]) == {"count": 2, "ratio": 1.1}                        # even count: the middle two
    assert accuracy([rec(1000, 900), rec(1000, 800), rec(1000, 850)])["ratio"] == 0.85


def test_only_finished_prints_with_a_real_estimate_count():
    odd = [rec(1000, 1100, "cancelled"), rec(1000, 1100, "failed"), rec(0, 1000), rec(59, 1000), rec(None, 1000), rec(1000, 0), rec(1000, None),
           rec(1000, 30000), {"result": "finished"}, rec("x", 1000), rec(True, 1000), rec(float("inf"), 5), rec(1000, float("inf"))]
    assert accuracy(odd) == {"count": 0, "ratio": None}
    assert accuracy(odd + [rec(1000, 1500)]) == {"count": 1, "ratio": 1.5}
    assert accuracy([rec(60, 60)]) == {"count": 1, "ratio": 1.0}                 # exactly a minute is enough to count


def test_only_the_newest_prints_decide():
    old = [rec(1000, 2000)] * 10
    new = [rec(1000, 1000)] * ACCURACY_PRINTS
    assert accuracy(old + new) == {"count": ACCURACY_PRINTS, "ratio": 1.0}


def test_summary_and_the_api_include_the_accuracy(tmp_path):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path))
    b = MockBackend(s)
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        assert c.get("/api/prints/summary").json()["accuracy"] == {"count": 0, "ratio": None}
        for est, dur in ((1000, 1100), (1000, 1100), (1000, 1100)):
            b.store.add_print({"ended": T0, "started": T0 - dur, "file": "a.3mf", "result": "finished", "duration_s": dur, "progress": 100,
                               "filament_g": 1, "estimated_s": est})
        assert c.get("/api/prints/summary").json()["accuracy"] == {"count": 3, "ratio": 1.1}
        item = c.get("/api/prints").json()["items"][0]
        assert item["estimated_s"] == 1000


def test_the_estimate_survives_a_backup_and_restore(tmp_path):
    from ffdash import backup
    from ffdash.maintenance import MaintenanceStore
    from ffdash.spools import SpoolStore
    ds = DataStore(tmp_path / "a")
    ds.add_print({"ended": T0, "started": T0 - 1100, "file": "a.3mf", "result": "finished", "duration_s": 1100, "progress": 100, "filament_g": 1, "estimated_s": 1000})
    data = backup.make(SpoolStore(None), MaintenanceStore(ds), ds, T0)
    ds2 = DataStore(tmp_path / "b")
    backup.restore(data, SpoolStore(None), MaintenanceStore(ds2), ds2)
    assert ds2.all_prints()[0]["estimated_s"] == 1000
