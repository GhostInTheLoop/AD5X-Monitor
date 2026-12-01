"""Turn a sliced G-code file into a compact drawing of what gets printed, layer by layer.

Only extruding moves are kept (travel is dropped), grouped by layer and tool, and thinned so that a large file
becomes a few hundred thousand points at most. The G-code is untrusted input: it is read as plain text, never
executed, and the work is bounded in bytes, time and output size.

Output (coordinates are integers in units of 0.1 mm):
  {"v": 1, "layer_count": N, "layer_step": k, "bbox": [x0, y0, x1, y1],
   "layers": [[index, z_mm, [[tool, x0, y0, x1, y1, ...], ...]], ...], "tools": {"0": "#RRGGBB"}}
Very tall or detailed files keep only every k-th layer (index says which); the last layer is always kept.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable, Iterator

MAX_BYTES = 80 * 1024 * 1024      # larger G-code is not previewed
MAX_POINTS = 250_000
MAX_LAYERS = 4000
MAX_SECONDS = 240.0
_WORD = re.compile(r"([XYZEIJ])\s*(-?(?:\d+\.?\d*|\.\d+))", re.I)
_TOOL = re.compile(r"^T(\d+)$", re.I)
DEFAULT_COLORS = ["#3B82F6", "#EF4444", "#22C55E", "#EAB308"]


class PreviewError(Exception):
    """The file cannot (or should not) be previewed."""


class _TooBig(Exception):
    pass


def _lines_from_file(path: Path) -> tuple[Iterator[str], Any]:
    """Open plain G-code, or the single plate G-code inside a sliced 3MF, as a stream of text lines."""
    if path.suffix.lower() == ".3mf":
        zf = zipfile.ZipFile(path)
        names = [n for n in zf.namelist() if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
        if len(names) != 1:
            zf.close()
            raise PreviewError("no single plate G-code in this 3MF")
        info = zf.getinfo(names[0])
        if info.file_size > MAX_BYTES:
            zf.close()
            raise PreviewError("G-code too large to preview")
        raw = zf.open(names[0])
        closer = lambda: (raw.close(), zf.close())  # noqa: E731
    else:
        if path.stat().st_size > MAX_BYTES:
            raise PreviewError("G-code too large to preview")
        raw = open(path, "rb")
        closer = raw.close

    def gen() -> Iterator[str]:
        seen = 0
        for chunk in raw:
            seen += len(chunk)
            if seen > MAX_BYTES + 1024:      # a zip entry that lies about its size
                raise PreviewError("G-code too large to preview")
            yield chunk.decode("utf-8", errors="ignore")

    return gen(), closer


def _flatten_arc(x0: float, y0: float, x1: float, y1: float, i: float, j: float, cw: bool) -> list[tuple[float, float]]:
    cx, cy = x0 + i, y0 + j
    r = math.hypot(x0 - cx, y0 - cy)
    if r < 1e-6 or r > 2000:
        return [(x1, y1)]
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    if cw:
        while a1 >= a0:
            a1 -= 2 * math.pi
    else:
        while a1 <= a0:
            a1 += 2 * math.pi
    if abs(a1 - a0) < 1e-9:  # full circle
        a1 = a0 + (-2 if cw else 2) * math.pi
    steps = max(2, min(180, int(abs(a1 - a0) / math.radians(6)) + 1))
    return [(cx + r * math.cos(a0 + (a1 - a0) * k / steps), cy + r * math.sin(a0 + (a1 - a0) * k / steps)) for k in range(1, steps + 1)]


def _parse(lines: Iterable[str], min_dist: float, step: int, deadline: float) -> dict[str, Any]:
    x = y = z = e = 0.0
    abs_xyz = abs_e = True
    tool = 0
    layers: list[list[Any]] = []          # [index, z, [[tool, coords...], ...]]
    total_layers = 0                       # every layer seen, kept or not
    layer_points = 0                       # points in the layer being built
    cur_z: float | None = None
    path: list[int] | None = None          # [tool, x0, y0, ...] being built
    last: tuple[float, float] | None = None      # last point written to the path
    tail: tuple[float, float] | None = None      # most recent point seen but skipped by the thinning
    points = 0
    minx = miny = math.inf
    maxx = maxy = -math.inf
    tools_seen: set[int] = set()

    def end_path() -> None:
        nonlocal path, last, tail, points, layer_points
        if path is not None and tail is not None and tail != last:   # a path always ends exactly where the last move ended
            path.extend((round(tail[0] * 10), round(tail[1] * 10)))
            points += 1
            layer_points += 1
        if path is not None and len(path) >= 5 and layers:
            layers[-1][2].append(path)
        path = None
        last = tail = None

    for n, raw in enumerate(lines):
        if not n & 0x3FFF and time.monotonic() > deadline:
            raise PreviewError("took too long to read")
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        cmd = line.split(None, 1)[0].upper()
        if cmd in ("G0", "G1", "G2", "G3"):
            words = {m.group(1).upper(): float(m.group(2)) for m in _WORD.finditer(line)}
            nx = (words["X"] if abs_xyz else x + words["X"]) if "X" in words else x
            ny = (words["Y"] if abs_xyz else y + words["Y"]) if "Y" in words else y
            nz = (words["Z"] if abs_xyz else z + words["Z"]) if "Z" in words else z
            if "E" in words:
                ne = words["E"] if abs_e else e + words["E"]
                extruding = ne > e + 1e-9
            else:
                ne, extruding = e, False
            is_arc = cmd in ("G2", "G3") and ("I" in words or "J" in words)
            moved_xy = is_arc or abs(nx - x) > 1e-9 or abs(ny - y) > 1e-9      # a full circle ends where it began
            if extruding and moved_xy and math.isfinite(nx + ny + nz):
                if cur_z is None or abs(nz - cur_z) > 0.004:
                    end_path()
                    if total_layers >= MAX_LAYERS:
                        raise PreviewError("too many layers to preview")
                    if layers and layers[-1][0] % step:      # the layer just finished is not one we keep
                        points -= layer_points
                        layers.pop()
                    layer_points = 0
                    layers.append([total_layers, round(nz, 3), []])
                    total_layers += 1
                    cur_z = nz
                if is_arc:
                    pts = _flatten_arc(x, y, nx, ny, words.get("I", 0.0), words.get("J", 0.0), cmd == "G2")
                else:
                    pts = [(nx, ny)]
                if path is None or (path[0] != tool):
                    end_path()
                    path = [tool, round(x * 10), round(y * 10)]
                    last = (x, y)
                    points += 1
                    layer_points += 1
                    tools_seen.add(tool)
                for px, py in pts:
                    if last is None or math.hypot(px - last[0], py - last[1]) >= min_dist:
                        path.extend((round(px * 10), round(py * 10)))
                        last, tail = (px, py), None
                        points += 1
                        layer_points += 1
                    else:
                        tail = (px, py)
                if points > MAX_POINTS:
                    raise _TooBig
                for px, py in [(x, y), *pts]:
                    minx, maxx, miny, maxy = min(minx, px), max(maxx, px), min(miny, py), max(maxy, py)
            else:
                end_path()
            x, y, z, e = nx, ny, nz, ne
        elif cmd == "G90":
            abs_xyz = True
        elif cmd == "G91":
            abs_xyz = False
        elif cmd == "M82":
            abs_e = True
        elif cmd == "M83":
            abs_e = False
        elif cmd == "G92":
            for m in _WORD.finditer(line):
                k, v = m.group(1).upper(), float(m.group(2))
                if k == "E":
                    e = v
                elif k == "X":
                    x = v
                elif k == "Y":
                    y = v
                elif k == "Z":
                    z = v
        else:
            t = _TOOL.match(cmd)
            if t:
                end_path()
                tool = min(int(t.group(1)), 15)
    end_path()
    layers = [lay for lay in layers if lay[2]]
    if not layers:
        raise PreviewError("no printed layers found")
    return {
        "v": 1, "layer_count": total_layers, "layer_step": step, "bbox": [minx, miny, maxx, maxy], "layers": layers,
        "tools": {str(t): DEFAULT_COLORS[t % len(DEFAULT_COLORS)] for t in sorted(tools_seen or {0})},
    }


def build_preview(path: Path, colors: dict[int, str] | None = None) -> dict[str, Any]:
    """Parse a G-code or sliced 3MF file. Raises PreviewError if it cannot be previewed."""
    deadline = time.monotonic() + MAX_SECONDS
    # Escalate (thin the lines, then keep fewer layers) until the result fits the point budget.
    for min_dist, step in ((0.3, 1), (0.7, 1), (1.2, 2), (1.6, 4), (2.2, 8), (3.0, 16)):
        closer = None
        try:
            lines, closer = _lines_from_file(path)
            out = _parse(lines, min_dist, step, deadline)
            break
        except _TooBig:
            continue
        except (zipfile.BadZipFile, OSError) as err:
            raise PreviewError("could not read the file") from err
        finally:
            if closer is not None:
                closer()
    else:
        raise PreviewError("too detailed to preview")
    for tool, color in (colors or {}).items():
        if str(tool) in out["tools"] and re.fullmatch(r"#[0-9A-Fa-f]{6}", color or ""):
            out["tools"][str(tool)] = color.upper()
    return out


def pack(preview: dict[str, Any]) -> bytes:
    """Compress for storage and transfer."""
    return gzip.compress(json.dumps(preview, separators=(",", ":")).encode(), 6)
