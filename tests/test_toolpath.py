import gzip
import io
import json
import math
import zipfile
from pathlib import Path

import pytest

from ffdash import toolpath
from ffdash.toolpath import PreviewError, build_preview, pack


def square(x0, y0, size, e, relative=False, step=None):
    """G1 moves around a square; returns (lines, new_e)."""
    pts = [(x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size), (x0, y0)]
    out = []
    for px, py in pts:
        e += size * 0.05
        out.append(f"G1 X{px:.3f} Y{py:.3f} E{(size * 0.05 if relative else e):.5f}")
    return out, e


def cube(layers=5, size=20.0, relative=False, z_hop=True, retract=True, second_body=False, tool_at=None):
    g = ["; test", "G90", "M83" if relative else "M82", "G92 E0", "G28"]
    e = 0.0
    for layer in range(layers):
        z = 0.2 * (layer + 1)
        if tool_at is not None and layer == tool_at:
            g.append("T1")
        if z_hop and layer:
            g.append(f"G1 Z{z + 0.4:.3f}")
        g.append(f"G0 X10 Y10 Z{z:.3f}" if not z_hop else f"G0 X10 Y10")
        if z_hop:
            g.append(f"G1 Z{z:.3f}")
        lines, e = square(10, 10, size, e, relative)
        g += lines
        if second_body:
            if retract:
                g.append("G1 E-0.8" if relative else f"G1 E{e - 0.8:.5f}")
            g.append("G0 X60 Y60")                       # travel
            if retract:
                g.append("G1 E0.8" if relative else f"G1 E{e:.5f}")
            lines, e = square(60, 60, 10, e, relative)
            g += lines
    return "\n".join(g) + "\n"


def run(tmp_path, text, name="part.gcode", **kw):
    p = tmp_path / name
    p.write_text(text)
    return build_preview(p, **kw)


def test_cube_layers_bbox_and_travel_is_dropped(tmp_path):
    out = run(tmp_path, cube(layers=5, second_body=True))
    assert out["layer_count"] == 5 and [l[1] for l in out["layers"]] == [0.2, 0.4, 0.6, 0.8, 1.0] and [l[0] for l in out["layers"]] == [0, 1, 2, 3, 4]
    x0, y0, x1, y1 = out["bbox"]
    assert (x0, y0, x1, y1) == (10, 10, 70, 70)
    for _, z, paths in out["layers"]:
        assert len(paths) == 2                              # the two bodies are separate polylines: the travel between is not drawn
        for path in paths:
            assert path[0] == 0 and len(path) % 2 == 1 and len(path) >= 5
    assert out["tools"] == {"0": "#3B82F6"}


@pytest.mark.parametrize("relative", [False, True])
def test_absolute_and_relative_extrusion_agree(tmp_path, relative):
    out = run(tmp_path, cube(layers=3, relative=relative, second_body=True))
    assert out["layer_count"] == 3 and all(len(p) == 2 for _, _, p in out["layers"])


def test_z_hop_and_retraction_do_not_create_layers_or_paths(tmp_path):
    hop = run(tmp_path, cube(layers=6, z_hop=True, retract=True, second_body=True))
    flat = run(tmp_path, cube(layers=6, z_hop=False, retract=False, second_body=True))
    assert hop["layer_count"] == flat["layer_count"] == 6
    assert [len(p) for _, _, p in hop["layers"]] == [len(p) for _, _, p in flat["layers"]]


def test_tool_change_and_color_override(tmp_path):
    out = run(tmp_path, cube(layers=4, tool_at=2), colors={0: "#ff0000", 1: "#00FF00", 7: "#123456", 2: "notacolor"})
    assert out["tools"] == {"0": "#FF0000", "1": "#00FF00"}
    tools_by_layer = [[p[0] for p in paths] for _, _, paths in out["layers"]]
    assert tools_by_layer == [[0], [0], [1], [1]]


def test_arcs_are_flattened_to_the_right_circle(tmp_path):
    text = "G90\nM82\nG92 E0\nG0 X110 Y100 Z0.2\nG2 X110 Y100 I-10 J0 E5.0\n"      # full clockwise circle, r=10, centre (100,100)
    out = run(tmp_path, text)
    pts = out["layers"][0][2][0][1:]
    coords = [(pts[i] / 10, pts[i + 1] / 10) for i in range(0, len(pts), 2)]
    assert len(coords) > 12
    assert all(abs(math.hypot(x - 100, y - 100) - 10) < 0.25 for x, y in coords)
    assert out["bbox"][0] == pytest.approx(90, abs=0.3) and out["bbox"][2] == pytest.approx(110, abs=0.3)


def test_dense_segments_are_thinned_but_the_end_is_kept(tmp_path):
    g = ["G90", "M82", "G92 E0", "G0 X0 Y0 Z0.2"]
    e = 0.0
    for i in range(1, 2001):                       # 2000 moves of 0.05 mm
        e += 0.001
        g.append(f"G1 X{i * 0.05:.3f} Y0 E{e:.5f}")
    out = run(tmp_path, "\n".join(g))
    path = out["layers"][0][2][0]
    assert len(path) < 2 * 500 and path[-2] == 1000 and path[-1] == 0          # ~0.3 mm spacing, endpoint at x=100 mm kept


def test_vase_mode_and_other_runaway_input_is_refused(tmp_path):
    g = ["G90", "M82", "G92 E0", "G0 X0 Y0 Z0"]
    for i in range(1, toolpath.MAX_LAYERS + 50):   # Z changes with every extruding move
        g.append(f"G1 X{i % 50} Y{(i * 7) % 50} Z{i * 0.01:.3f} E{i * 0.01:.4f}")
    with pytest.raises(PreviewError, match="too many layers"):
        run(tmp_path, "\n".join(g))


def test_point_cap_thins_further_then_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(toolpath, "MAX_POINTS", 3000)
    g = ["G90", "M82", "G92 E0", "G0 X0 Y0 Z0.2"]
    e = 0.0
    for i in range(1, 8001):                       # a long winding line: far more than 3000 points at 0.3 mm
        e += 0.01
        g.append(f"G1 X{(i * 0.4) % 200:.3f} Y{(i * 0.4) // 200 * 0.5:.3f} E{e:.4f}")
    out = run(tmp_path, "\n".join(g))
    assert sum((len(p) - 1) // 2 for _, _, ps in out["layers"] for p in ps) <= 3000
    monkeypatch.setattr(toolpath, "MAX_POINTS", 50)
    with pytest.raises(PreviewError, match="too detailed"):
        run(tmp_path, "\n".join(g))


def test_tall_files_keep_every_nth_layer_but_report_the_true_count_and_keep_the_last(tmp_path, monkeypatch):
    monkeypatch.setattr(toolpath, "MAX_POINTS", 800)
    g = ["G90", "M83", "G92 E0"]
    for layer in range(1, 301):                              # 300 layers of 4 long, unthinnable lines: 1500 points if all kept
        z = 0.2 * layer
        g.append(f"G0 X10 Y10 Z{z:.2f}")
        for px, py in ((150, 10), (150, 150), (10, 150), (10, 10)):
            g.append(f"G1 X{px} Y{py} E1.0")
    out = run(tmp_path, "\n".join(g))
    idx = [l[0] for l in out["layers"]]
    assert out["layer_count"] == 300 and out["layer_step"] > 1                     # the true layer count survives
    assert idx == sorted(idx) and idx[0] == 0 and idx[-1] == 299                   # first and last layer kept
    assert all(i % out["layer_step"] == 0 for i in idx[:-1])
    assert sum((len(p) - 1) // 2 for _, _, ps in out["layers"] for p in ps) <= 800
    assert [l[1] for l in out["layers"]][-1] == pytest.approx(60.0)                # z of the last layer


def test_size_and_time_limits(tmp_path, monkeypatch):
    p = tmp_path / "x.gcode"
    p.write_text(cube())
    monkeypatch.setattr(toolpath, "MAX_BYTES", 100)
    with pytest.raises(PreviewError, match="too large"):
        build_preview(p)
    monkeypatch.setattr(toolpath, "MAX_BYTES", 80 * 1024 * 1024)
    monkeypatch.setattr(toolpath, "MAX_SECONDS", -1.0)
    with pytest.raises(PreviewError, match="too long"):
        build_preview(p)


def make_3mf(path: Path, plates: dict[str, str]):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", "<model/>")
        for name, text in plates.items():
            z.writestr(name, text)


def test_3mf_input_single_plate_only(tmp_path, monkeypatch):
    p = tmp_path / "m.3mf"
    make_3mf(p, {"Metadata/plate_1.gcode": cube(layers=3)})
    assert build_preview(p)["layer_count"] == 3
    make_3mf(p, {"Metadata/plate_1.gcode": cube(), "Metadata/plate_2.gcode": cube()})
    with pytest.raises(PreviewError):
        build_preview(p)
    make_3mf(p, {})
    with pytest.raises(PreviewError):
        build_preview(p)
    make_3mf(p, {"Metadata/plate_1.gcode": cube(layers=3)})
    monkeypatch.setattr(toolpath, "MAX_BYTES", 50)                     # an entry larger than the cap (zip bomb style)
    with pytest.raises(PreviewError, match="too large"):
        build_preview(p)
    (tmp_path / "bad.3mf").write_bytes(b"not a zip at all")
    with pytest.raises(PreviewError):
        build_preview(tmp_path / "bad.3mf")


def test_hostile_and_garbage_input_never_crashes(tmp_path):
    for text in ("\x00\x01\x02" * 1000, "G1 X" + "9" * 400 + " Y1 E1\n" * 5, "G1 X1 Y1 Z1 E1\n" * 3 + "G2 X1 Y1 I0 J0 E5\n" + "T999\nG1 X5 Y5 E9\n",
                 "; only comments\n" * 100, "G1 X1e5 Y2 E1\n"):
        try:
            out = run(tmp_path, text)
            assert out["layer_count"] >= 1
        except PreviewError:
            pass


def test_pack_roundtrip(tmp_path):
    out = run(tmp_path, cube(layers=2))
    blob = pack(out)
    assert json.loads(gzip.decompress(blob)) == json.loads(json.dumps(out))
    assert len(blob) < len(json.dumps(out))
