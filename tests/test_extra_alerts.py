"""Bed cooled, filament runout, stalled print, and printer offline/reconnected alerts."""
import asyncio

import pytest

from ffdash.config import Settings
from ffdash.events import COOL_EXPIRY, JobEvents, Notifier
from ffdash.jobs import JobTracker
from ffdash.store import DataStore

T0 = 1_800_000_000


def st(state="printing", t=0, bed=60.0, bed_target=0.0, progress=10.0, layer=5, slot=None, slots=None, **kw):
    """A status update `t` seconds after T0, shaped like the sanitized status the page and the tracker receive."""
    station = None
    if slots is not None:
        station = {"current_slot": slot or 0, "loading_slot": 0, "slots": slots}
    return {"state": state, "updated_at": T0 + t, "file": "part.gcode", "name": "Shop", "progress": progress, "layer": layer,
            "total_layers": 100, "elapsed_s": 600, "error_code": "", "filament": {"weight_g": 8.0},
            "temps": {"nozzle": {"current": 200.0, "target": 200.0}, "bed": {"current": bed, "target": bed_target}, "chamber": None},
            "station": station, **kw}


def names(events):
    return [e["event"] for e in events]


def run(tracker, updates):
    out = []
    for u in updates:
        out += tracker.feed(u)
    return out


# ---------------------------------------------------------------- bed cooled


def test_cooled_fires_once_after_a_print_ends_when_the_bed_drops_below_the_limit():
    t = JobEvents(cooled_below=40)
    ev = run(t, [st("ready", 0), st("printing", 10), st("completed", 20, bed=60),
                 st("ready", 30, bed=55), st("ready", 40, bed=45), st("ready", 50, bed=39.5), st("ready", 60, bed=30)])
    assert names(ev) == ["started", "finished", "cooled"]
    cooled = ev[-1]
    assert cooled["bed_c"] == 39.5 and cooled["below_c"] == 40 and cooled["minutes"] == 0 and cooled["file"] == "part.gcode"


@pytest.mark.parametrize("end_state,end_event", [("cancelled", "cancelled"), ("error", "failed")])
def test_cooled_also_follows_cancelled_and_failed_prints(end_state, end_event):
    t = JobEvents(cooled_below=40)
    ev = run(t, [st("ready", 0), st("printing", 10), st(end_state, 20, bed=70), st("ready", 30, bed=38)])
    assert names(ev) == ["started", end_event, "cooled"]


def test_cooled_waits_for_the_next_update_even_if_the_bed_is_already_cool():
    t = JobEvents(cooled_below=40)
    ev = run(t, [st("ready", 0), st("printing", 10), st("completed", 20, bed=30)])
    assert names(ev) == ["started", "finished"]                       # no duplicate alert on the same update
    assert names(t.feed(st("ready", 30, bed=30))) == ["cooled"]


def test_cooled_is_cancelled_by_reheating_or_a_new_print_and_expires():
    t = JobEvents(cooled_below=40)
    run(t, [st("ready", 0), st("printing", 10), st("completed", 20, bed=60)])
    assert names(t.feed(st("ready", 30, bed=55, bed_target=60))) == []        # heater on again (preheat): stop waiting
    assert names(t.feed(st("ready", 40, bed=30))) == []
    t2 = JobEvents(cooled_below=40)
    run(t2, [st("ready", 0), st("printing", 10), st("completed", 20, bed=60), st("printing", 30, bed=55)])
    assert names(t2.feed(st("completed", 40, bed=30))) == ["finished"]       # the new job's end restarts the wait
    t3 = JobEvents(cooled_below=40)
    run(t3, [st("ready", 0), st("printing", 10), st("completed", 20, bed=60)])
    assert names(t3.feed(st("ready", 20 + COOL_EXPIRY + 5, bed=30))) == []   # waited too long: no stale alert


def test_cooled_is_not_sent_for_a_printer_that_was_just_idle_or_for_a_job_in_progress_at_start():
    t = JobEvents()
    assert names(run(t, [st("ready", 0, bed=25), st("ready", 10, bed=25)])) == []
    t2 = JobEvents()
    assert names(run(t2, [st("printing", 0), st("printing", 10)])) == []
    assert names(t2.feed(st("completed", 20, bed=30))) == ["finished"]


# ---------------------------------------------------------------- filament runout


def slots(*have):
    return [{"id": i + 1, "name": "PLA", "color": "#FF0000", "has_filament": h} for i, h in enumerate(have)]


def test_runout_needs_the_feeding_slot_to_be_empty_on_consecutive_updates_and_fires_once():
    t = JobEvents()
    ev = run(t, [st("ready", 0), st("printing", 5, slot=2, slots=slots(True, True)),
                 st("printing", 10, slot=2, slots=slots(True, False)),        # first empty update: not yet
                 st("printing", 15, slot=2, slots=slots(True, False)),        # second: alert
                 st("printing", 20, slot=2, slots=slots(True, False)), st("printing", 25, slot=2, slots=slots(True, False))])
    assert names(ev) == ["started", "runout"]
    assert ev[-1]["slot"] == 2 and ev[-1]["material"] == "PLA" and ev[-1]["color"] == "#FF0000"


def test_runout_ignores_flicker_other_slots_and_slot_changes():
    t = JobEvents()
    ev = run(t, [st("ready", 0), st("printing", 5, slot=1, slots=slots(True, True, False)),
                 st("printing", 10, slot=1, slots=slots(True, True, False)),    # slot 3 is empty but is not feeding the print
                 st("printing", 15, slot=1, slots=slots(False, True, True)),    # one empty update ...
                 st("printing", 20, slot=1, slots=slots(True, True, True)),     # ... then fine again
                 st("printing", 25, slot=1, slots=slots(False, True, True)),    # empty once ...
                 st("printing", 30, slot=2, slots=slots(False, True, True))])   # ... but the printer switched to a loaded slot
    assert names(ev) == ["started"]


def test_runout_is_reported_again_for_another_slot_and_reset_for_a_new_job():
    t = JobEvents()
    empty1, empty2 = slots(False, True), slots(True, False)
    ev = run(t, [st("ready", 0), st("printing", 5, slot=1, slots=empty1), st("printing", 10, slot=1, slots=empty1),
                 st("printing", 15, slot=2, slots=empty2), st("printing", 20, slot=2, slots=empty2),
                 st("printing", 25, slot=1, slots=empty1), st("printing", 30, slot=1, slots=empty1)])
    assert [(e["event"], e.get("slot")) for e in ev] == [("started", None), ("runout", 1), ("runout", 2)]   # slot 1 not repeated
    run(t, [st("completed", 40, slots=empty1), st("ready", 45, slots=empty1), st("printing", 50, slot=1, slots=empty1)])
    assert names(t.feed(st("printing", 55, slot=1, slots=empty1))) == ["runout"]                              # new job: fresh


def test_runout_also_fires_when_the_printer_has_paused_and_never_without_a_job_or_a_station():
    t = JobEvents()
    ev = run(t, [st("ready", 0), st("printing", 5, slot=1, slots=slots(True)), st("paused", 10, slot=1, slots=slots(False)),
                 st("paused", 15, slot=1, slots=slots(False))])
    assert names(ev) == ["started", "paused", "runout"]
    idle = JobEvents()
    assert names(run(idle, [st("ready", 0, slot=1, slots=slots(False)), st("ready", 5, slot=1, slots=slots(False)),
                            st("ready", 10, slot=1, slots=slots(False))])) == []
    nostation = JobEvents()
    assert names(run(nostation, [st("ready", 0), st("printing", 5), st("printing", 10)])) == ["started"]


# ---------------------------------------------------------------- stalled


def test_stalled_fires_once_when_nothing_moves_and_rearms_when_progress_returns():
    t = JobEvents(stall_minutes=20)
    ev = run(t, [st("ready", 0), st("printing", 10, progress=10.0, layer=5), st("printing", 600, progress=10.0, layer=5),
                 st("printing", 1209, progress=10.0, layer=5)])                 # 19m59s: not yet
    assert names(ev) == ["started"]
    ev = t.feed(st("printing", 1211, progress=10.0, layer=5))                    # 20m01s
    assert names(ev) == ["stalled"] and ev[0]["minutes"] == 20 and ev[0]["progress"] == 10.0
    assert names(run(t, [st("printing", 1800, progress=10.0, layer=5), st("printing", 2400, progress=10.0, layer=5)])) == []   # once
    assert names(t.feed(st("printing", 2500, progress=10.1, layer=5))) == []     # moving again: re-armed
    assert names(t.feed(st("printing", 2500 + 21 * 60, progress=10.1, layer=5))) == ["stalled"]


def test_stalled_does_not_count_pauses_heating_or_slow_but_moving_prints():
    t = JobEvents(stall_minutes=20)
    ev = run(t, [st("ready", 0), st("heating", 10), st("heating", 3000), st("printing", 3010), st("paused", 3020),
                 st("paused", 9000), st("printing", 9010)])
    assert "stalled" not in names(ev)                                            # long pause / heating are not stalls
    slow = JobEvents(stall_minutes=20)
    updates = [st("ready", 0)] + [st("printing", 10 + i * 900, progress=10.0 + i * 0.1) for i in range(12)]   # 0.1% every 15 min
    assert "stalled" not in names(run(slow, updates))


def test_stall_threshold_is_configurable():
    t = JobEvents(stall_minutes=5)
    ev = run(t, [st("ready", 0), st("printing", 10), st("printing", 400)])
    assert names(ev) == ["started", "stalled"]


# ---------------------------------------------------------------- heater lost


def temps(nozzle=(200.0, 200.0), bed=(60.0, 60.0)):
    return {"nozzle": {"current": nozzle[0], "target": nozzle[1]}, "bed": {"current": bed[0], "target": bed[1]}, "chamber": None}


def hot(state, t, **kw):
    u = st(state, t, progress=10.0 + t / 1000)
    u["temps"] = temps(**kw)
    return u


def test_heater_lost_fires_once_after_90_seconds_well_under_target():
    t = JobEvents()
    ev = run(t, [st("ready", 0), hot("printing", 10), hot("printing", 20, nozzle=(150.0, 200.0)), hot("printing", 109, nozzle=(120.0, 200.0))])
    assert names(ev) == ["started"]                                               # 89 s under target: not yet
    ev = t.feed(hot("printing", 111, nozzle=(100.0, 200.0)))                       # 91 s
    assert names(ev) == ["heater_lost"]
    e = ev[0]
    assert e["heater"] == "nozzle" and e["current_c"] == 100.0 and e["target_c"] == 200.0 and e["seconds"] == 91
    assert names(run(t, [hot("printing", 300, nozzle=(90.0, 200.0)), hot("printing", 900, nozzle=(80.0, 200.0))])) == []   # once


def test_heater_lost_rearms_after_it_recovers_and_covers_the_bed():
    t = JobEvents()
    run(t, [st("ready", 0), hot("printing", 10)])
    assert names(run(t, [hot("printing", 20, bed=(30.0, 60.0)), hot("printing", 120, bed=(30.0, 60.0))])) == ["heater_lost"]
    assert t.feed(hot("printing", 130)) == []                                      # back to normal
    ev = run(t, [hot("printing", 200, bed=(30.0, 60.0)), hot("printing", 300, bed=(30.0, 60.0))])
    assert names(ev) == ["heater_lost"] and ev[0]["heater"] == "bed"                # a second occurrence is reported again


def test_heater_lost_ignores_dips_that_recover_and_small_drops():
    t = JobEvents()
    ev = run(t, [st("ready", 0), hot("printing", 10), hot("printing", 20, nozzle=(160.0, 200.0)), hot("printing", 100, nozzle=(160.0, 200.0)),
                 hot("printing", 105), hot("printing", 190, nozzle=(160.0, 200.0)), hot("printing", 250, nozzle=(160.0, 200.0))])
    assert "heater_lost" not in names(ev)                                          # the 90 s clock restarts after each recovery
    small = JobEvents()
    ev = run(small, [st("ready", 0)] + [hot("printing", 10 + i * 30, nozzle=(176.0, 200.0)) for i in range(20)])   # 24 C under: a fan dip
    assert "heater_lost" not in names(ev)


def test_heater_lost_only_while_printing_and_only_with_a_real_target():
    t = JobEvents()
    ev = run(t, [st("ready", 0), hot("heating", 10, nozzle=(25.0, 220.0)), hot("heating", 400, nozzle=(25.0, 220.0)),
                 hot("printing", 410), hot("paused", 420, nozzle=(100.0, 200.0)), hot("paused", 900, nozzle=(100.0, 200.0)),
                 hot("printing", 910, nozzle=(25.0, 0.0)), hot("printing", 2000, nozzle=(25.0, 0.0)),        # heater off: target 0
                 hot("printing", 2010, nozzle=(5.0, 40.0)), hot("printing", 4000, nozzle=(5.0, 40.0))])    # target below 50: effectively off
    assert "heater_lost" not in names(ev)                                          # warm-up, a pause or a heater that is off are not faults
    none = JobEvents()
    bare = st("printing", 10); bare["temps"] = None
    assert names(run(none, [st("ready", 0), bare, st("printing", 400)])) == ["started"]


def test_heater_lost_reaches_the_webhook_and_home_assistant_with_its_fields():
    async def go():
        cap = Capture()
        tr = JobTracker(cap, DataStore(None))
        for u in [st("ready", 0), hot("printing", 10), hot("printing", 20, nozzle=(100.0, 200.0)), hot("printing", 120, nozzle=(100.0, 200.0))]:
            tr.process(u)
        await asyncio.sleep(0.05)
        got = [e for e in cap.sent if e["event"] == "heater_lost"]
        assert len(got) == 1 and got[0]["heater"] == "nozzle"
    asyncio.run(go())


# ---------------------------------------------------------------- offline / reconnected (tracker level)


class Capture(Notifier):
    def __init__(self):
        super().__init__("http://x/y")
        self.sent = []

    async def send(self, event):
        self.sent.append(event)
        return True


def tracker(tmp_path=None):
    cap = Capture()
    return JobTracker(cap, DataStore(tmp_path), offline_after=120), cap


async def drive(tr, steps):
    for kind, arg in steps:
        tr.process(arg) if kind == "ok" else tr.link_failed(arg)
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)


def test_offline_alert_during_a_print_then_reconnected_once():
    async def go():
        tr, cap = tracker()
        await drive(tr, [("ok", st("ready", 0)), ("ok", st("printing", 10))])
        await drive(tr, [("fail", T0 + 100), ("fail", T0 + 150), ("fail", T0 + 219)])          # 119 s: not yet
        assert [e["event"] for e in cap.sent] == ["started"]
        await drive(tr, [("fail", T0 + 221), ("fail", T0 + 260), ("fail", T0 + 400)])          # offline once
        await drive(tr, [("ok", st("printing", 500, progress=20.0, layer=9))])
        await drive(tr, [("ok", st("printing", 510, progress=20.5, layer=9))])
        return [(e["event"], e.get("minutes")) for e in cap.sent], cap.sent

    seen, sent = asyncio.run(go())
    assert [n for n, _ in seen] == ["started", "offline", "reconnected"]
    assert sent[1]["file"] == "part.gcode" and sent[1]["progress"] == 10.0 and sent[1]["printer"] == "Shop"   # last known values
    assert seen[1][1] == 2 and seen[2][1] >= 6


def test_no_offline_alert_when_idle_or_for_a_short_blip():
    async def go():
        tr, cap = tracker()
        await drive(tr, [("ok", st("ready", 0)), ("fail", T0 + 1), ("fail", T0 + 400), ("fail", T0 + 900)])     # idle printer
        await drive(tr, [("ok", st("printing", 1000)), ("ok", st("printing", 1010))])
        await drive(tr, [("fail", T0 + 1020), ("fail", T0 + 1060)])                                            # a 40 s blip
        await drive(tr, [("ok", st("printing", 1100, progress=11.0))])
        return [e["event"] for e in cap.sent]

    assert asyncio.run(go()) == ["started"]


def test_new_alerts_are_not_recorded_as_prints(tmp_path):
    async def go():
        tr, cap = tracker(tmp_path)
        await drive(tr, [("ok", st("ready", 0)), ("ok", st("printing", 10, slot=1, slots=slots(False))),
                         ("ok", st("printing", 20, slot=1, slots=slots(False))), ("ok", st("completed", 30, bed=60)),
                         ("ok", st("ready", 40, bed=30))])
        return [e["event"] for e in cap.sent]

    assert asyncio.run(go()) == ["started", "runout", "finished", "cooled"]
    assert [r["result"] for r in DataStore(tmp_path).prints()["items"]] == ["finished"]       # only the real print is logged


# ---------------------------------------------------------------- configuration


def test_thresholds_come_from_the_settings_and_the_add_on_options():
    import run

    env = run.env_from_options({"check_code": "12345678", "cooled_below_c": 35, "stall_minutes": 45})
    s = Settings.from_env(env)
    assert (s.cooled_below, s.stall_minutes) == (35, 45)
    d = Settings.from_env(run.env_from_options({"check_code": "12345678"}))
    assert (d.cooled_below, d.stall_minutes) == (40, 20)
    clamped = Settings.from_env({**env, "FF_COOLED_BELOW": "5", "FF_STALL_MINUTES": "9999"})
    assert (clamped.cooled_below, clamped.stall_minutes) == (25, 240)
