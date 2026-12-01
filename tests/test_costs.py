"""Filament and electricity cost of each print."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import ConfigError, Settings  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.spools import SpoolError, SpoolStore  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}
T = 1_800_000_000


def spool(store, price=20.0, initial=1000, **kw):
    return store.create({"material": "PLA", "initial_g": initial, "price": price, **kw}, now=T)


def run_job(tracker, file="a.gcode", filament_g=100.0, elapsed_s=7200, end="completed", progress=100):
    base = {"connected": True, "file": file, "updated_at": T, "name": "AD5X", "station": {"current_slot": 1, "slots": []}}
    tracker.process({**base, "state": "ready", "progress": 0})
    tracker.process({**base, "state": "printing", "progress": 5, "elapsed_s": 60})
    tracker.process({**base, "state": "printing", "progress": progress, "elapsed_s": elapsed_s, "filament": {"weight_g": filament_g}})
    tracker.process({**base, "state": end, "progress": progress, "elapsed_s": elapsed_s, "filament": {"weight_g": filament_g}})


def tracker_with(spools, **kw):
    store = DataStore(None)
    return JobTracker(Notifier(""), store, spools=spools, **kw), store


# ---------------------------------------------------------------- the price of a spool


def test_price_is_validated_and_defaults_to_unknown():
    s = SpoolStore(None)
    assert spool(s, price=18.999)["price"] == 19.0
    assert s.create({"material": "PLA", "initial_g": 1}, now=T)["price"] == 0.0                     # not given: unknown
    assert s.create({"material": "PLA", "initial_g": 1, "price": ""}, now=T)["price"] == 0.0
    assert s.create({"material": "PLA", "initial_g": 1, "price": None}, now=T)["price"] == 0.0
    for bad in ("12", True, -1, 100001, float("nan"), float("inf"), [5], {"a": 1}):
        with pytest.raises(SpoolError):
            s.create({"material": "PLA", "initial_g": 1, "price": bad}, now=T)
    a = spool(s)
    assert s.update(a["id"], {"price": 25})["price"] == 25.0


def test_price_survives_saving_backups_and_export_import(tmp_path):
    s = SpoolStore(tmp_path)
    a = spool(s, price=18.5)
    s2 = SpoolStore(tmp_path)                                                                          # reloaded from disk
    assert s2.get(a["id"])["price"] == 18.5
    other = SpoolStore(None)
    other.import_(s.export(), replace=True)
    assert [x["price"] for x in other.view()["spools"]] == [18.5]
    old_file = json.loads((tmp_path / "spools.json").read_text())
    for sp in old_file["spools"]:
        sp.pop("price")                                                                                # a list saved by an older version
    (tmp_path / "spools.json").write_text(json.dumps(old_file))
    assert SpoolStore(tmp_path).get(a["id"])["price"] == 0.0


# ---------------------------------------------------------------- what a print cost


def test_filament_cost_is_grams_times_price_per_gram_and_is_fixed_at_the_time():
    s = SpoolStore(None)
    a = spool(s, price=20.0, initial=1000)
    s.load_into(a["id"], 1)
    tracker, store = tracker_with(s)
    run_job(tracker, filament_g=100.0)
    rec = store.prints()["items"][0]
    assert rec["filament_g"] == 100.0 and rec["filament_cost"] == 2.0 and "energy_cost" not in rec
    assert s.usage[-1]["cost"] == 2.0
    s.update(a["id"], {"price": 40.0})                                                                  # a later price change...
    assert s.usage[-1]["cost"] == 2.0 and store.prints()["items"][0]["filament_cost"] == 2.0          # ...does not rewrite history
    run_job(tracker, file="b.gcode", filament_g=50.0)
    assert store.prints()["items"][0]["filament_cost"] == 2.0                                          # 50 g x 40/1000
    assert store.prints()["totals"]["cost"] == 4.0


def test_a_partial_print_is_charged_for_what_it_used():
    s = SpoolStore(None)
    a = spool(s, price=30.0, initial=1000)
    s.load_into(a["id"], 1)
    s.set_plan("a.gcode", [{"slot": 1, "grams": 200.0}], now=T)
    tracker, store = tracker_with(s)
    tracker.process({"connected": True, "state": "ready", "file": "a.gcode", "updated_at": T})
    tracker.spools.bind("a.gcode", now=T + 1)
    s.active = s.active or {"file": "a.gcode", "t": T, "tools": [{"slot": 1, "grams": 200.0}]}
    run_job(tracker, filament_g=100.0, end="cancelled", progress=50)
    rec = store.prints()["items"][0]
    assert rec["result"] == "cancelled" and rec["filament_cost"] == 3.0                                 # half of 200 g at 0.03 each


def test_no_price_or_no_spool_means_no_cost_not_zero_pounds():
    s = SpoolStore(None)
    a = spool(s, price=0.0)
    s.load_into(a["id"], 1)
    tracker, store = tracker_with(s)
    run_job(tracker, filament_g=100.0)
    rec = store.prints()["items"][0]
    assert "filament_cost" not in rec and store.prints()["totals"]["cost"] == 0.0
    tracker2, store2 = tracker_with(SpoolStore(None))                                                   # nothing loaded in the slot
    run_job(tracker2, filament_g=100.0)
    assert "filament_cost" not in store2.prints()["items"][0]


def test_electricity_cost_needs_both_the_price_and_the_power():
    for kwh, watts, expect in ((1.0, 150, 0.3), (0.0, 150, None), (1.0, 0, None), (0.5, 150, 0.15)):
        tracker, store = tracker_with(SpoolStore(None), kwh_price=kwh, printer_watts=watts)
        run_job(tracker, elapsed_s=7200)
        rec = store.prints()["items"][0]
        assert rec.get("energy_cost") == expect, (kwh, watts)                                           # 2 h x 0.15 kW x price per kWh
    tracker, store = tracker_with(SpoolStore(None), kwh_price=0.3, printer_watts=120)
    run_job(tracker, elapsed_s=0)
    assert "energy_cost" not in store.prints()["items"][0]


def test_totals_add_filament_and_electricity():
    s = SpoolStore(None)
    a = spool(s, price=20.0)
    s.load_into(a["id"], 1)
    tracker, store = tracker_with(s, kwh_price=0.5, printer_watts=200)
    run_job(tracker, filament_g=100.0, elapsed_s=3600)
    rec = store.prints()["items"][0]
    assert rec["filament_cost"] == 2.0 and rec["energy_cost"] == 0.1
    assert store.prints()["totals"]["cost"] == 2.1


# ---------------------------------------------------------------- settings and the page


def test_settings_for_costs_are_clamped_and_validated():
    s = Settings.from_env({"FF_MOCK": "1", "FF_CURRENCY": " £ ", "FF_KWH_PRICE": "0.28", "FF_PRINTER_WATTS": "150"})
    assert (s.currency, s.kwh_price, s.printer_watts) == ("£", 0.28, 150)
    big = Settings.from_env({"FF_MOCK": "1", "FF_KWH_PRICE": "99999", "FF_PRINTER_WATTS": "99999"})
    assert (big.kwh_price, big.printer_watts) == (10.0, 2000)
    neg = Settings.from_env({"FF_MOCK": "1", "FF_KWH_PRICE": "-3", "FF_PRINTER_WATTS": "-5"})
    assert (neg.kwh_price, neg.printer_watts) == (0.0, 0)
    assert Settings.from_env({"FF_MOCK": "1"}).currency == "£"
    for bad in ("<b>", "EURO!", "a&b", "\x00", "'x", '"', "12345"):
        with pytest.raises(ConfigError):
            Settings(mock=True, currency=bad).validate()
    Settings(mock=True, currency="").validate()                                                          # no symbol at all is fine


def test_the_page_gets_the_currency_and_the_options_exist():
    c = TestClient(create_app(Settings(mock=True, poll_seconds=60, currency="£"), MockBackend(Settings(mock=True))), base_url="http://localhost")
    with c:
        assert c.get("/api/config").json()["currency"] == "£"
    cfg = yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text())
    assert cfg["options"]["currency"] == "£" and cfg["options"]["electricity_price"] == 0 and cfg["options"]["printer_watts"] == 0
    assert cfg["schema"]["electricity_price"] == "float(0,1000)" and cfg["schema"]["printer_watts"] == "int(0,2000)"
    assert set(cfg["options"]) == set(cfg["schema"])
    tr = yaml.safe_load((ROOT / "ad5x_monitor/translations/en.yaml").read_text())
    assert set(tr["configuration"]) == set(cfg["options"])
    import importlib
    run = importlib.import_module("run")
    env = run.env_from_options({"check_code": "12345678", "currency": "£", "electricity_price": 28, "printer_watts": 150})
    assert (env["FF_CURRENCY"], env["FF_KWH_PRICE"], env["FF_PRINTER_WATTS"]) == ("£", "0.28", "150")                  # entered in pence
    for pence, expected in ((29.9, 0.299), (0, 0.0), (None, 0.0), ("", 0.0), (150, 1.5), (7.25, 0.0725)):
        got = run.env_from_options({"check_code": "12345678", "electricity_price": pence})["FF_KWH_PRICE"]
        assert float(got) == expected, (pence, got)
    assert Settings.from_env({"FF_MOCK": "1", "FF_KWH_PRICE": run.env_from_options({"check_code": "12345678", "electricity_price": 29.9})["FF_KWH_PRICE"]}).kwh_price == 0.299


def test_spool_api_accepts_a_price():
    c = TestClient(create_app(Settings(mock=True, poll_seconds=60), MockBackend(Settings(mock=True))), base_url="http://localhost")
    with c:
        r = c.post("/api/spools", json={"material": "PLA", "initial_g": 1000, "price": 17.99}, headers=H)
        assert r.status_code == 200 and r.json()["price"] == 17.99
        assert c.post("/api/spools", json={"material": "PLA", "initial_g": 1000, "price": -2}, headers=H).status_code == 422
        assert c.post("/api/spools", json={"material": "PLA", "initial_g": 1000, "price": "free"}, headers=H).status_code == 422


def test_page_shows_the_costs():
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text()
    for needle in ("const money", "Price paid", "filament_cost", "energy_cost", "t.cost", "state.cfg.currency"):
        assert needle in js, needle
