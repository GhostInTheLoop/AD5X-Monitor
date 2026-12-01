"""Print history as a CSV file for spreadsheets.

Spreadsheet programs run a cell that starts with = + - @ (or a tab or carriage return) as a formula, and a file name or
error code comes from outside, so such cells are made harmless with a leading apostrophe. Everything else is written
with the csv module's quoting, so commas, quotes and line breaks in a name cannot break the columns.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Any

COLUMNS = ("started", "ended", "file", "result", "duration_min", "filament_g", "filament_cost", "energy_cost", "total_cost", "error_code")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def safe_text(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else 0.0


def _when(ts: Any) -> str:
    n = _num(ts)
    if n <= 0:
        return ""
    try:
        return datetime.fromtimestamp(n, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def prints_csv(records: list[dict[str, Any]]) -> str:
    """Oldest first, one row per print. The text starts with a byte-order mark so that Excel reads the file as UTF-8."""
    out = io.StringIO()
    out.write("﻿")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for r in records:
        filament, energy = _num(r.get("filament_cost")), _num(r.get("energy_cost"))
        writer.writerow([
            _when(r.get("started")), _when(r.get("ended")), safe_text(r.get("file")), safe_text(r.get("result")),
            round(_num(r.get("duration_s")) / 60, 1), round(_num(r.get("filament_g")), 1),
            round(filament, 2), round(energy, 2), round(filament + energy, 2), safe_text(r.get("error_code")),
        ])
    return out.getvalue()
