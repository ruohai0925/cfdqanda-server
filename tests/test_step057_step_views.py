"""
Step 057: deterministic views for step-by-step controlled mode (v2).

Parsers run on text fixtures copied from real cases (tests/fixtures/step_mode):
  cylinder  - Mach 3 cylinder, rhoCentralFoam (#870 after the fix)
  cavity    - lid-driven cavity, icoFoam (#861)
  checkmesh_failed.txt - real checkMesh output for a 3000:1 aspect-ratio mesh
Rendering tests need pyvista and a display (xvfb-run) and OpenFOAM's blockMesh;
they skip otherwise.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import step_views as sv  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "step_mode")


def _read(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


# ---------------------------------------------------------------- checkMesh

def test_mesh_quality_cylinder_ok():
    q = sv.mesh_quality(_read("checkmesh_cylinder_ok.txt"))
    assert q["cells"] == 28800 and q["points"] == 58560 and q["faces"] == 115680
    assert q["non_orthogonality_max"] == pytest.approx(56.8328)
    assert q["non_orthogonality_avg"] == pytest.approx(23.9375)
    assert q["skewness_max"] == pytest.approx(2.19177)
    assert q["aspect_ratio_max"] == pytest.approx(3.9643)
    assert q["verdict"] == "Mesh OK"
    assert q["checks_failed"] == []
    assert q["patches"]["cylinder"] == {"faces": 480, "points": 960,
                                        "surface": "ok (non-closed singly connected)"}
    assert set(q["patches"]) == {"cylinder", "outlet", "top", "inlet", "bottom", "frontAndBack"}
    assert q["bounding_box"] == [[-3.0, -4.0, 0.0], [6.0, 4.0, 0.1]]
    assert q["solution_directions"] == 2


def test_mesh_quality_failed_checks():
    q = sv.mesh_quality(_read("checkmesh_failed.txt"))
    assert q["verdict"] == "Failed 1 mesh checks"
    assert len(q["checks_failed"]) == 1
    assert q["checks_failed"][0].startswith("***High aspect ratio cells found")
    assert q["cells"] == 3000
    assert q["aspect_ratio_max"] == pytest.approx(3000)


def test_mesh_quality_garbage_is_harmless():
    q = sv.mesh_quality("FOAM FATAL ERROR: cannot find file constant/polyMesh/points")
    assert q["verdict"] == "unknown"
    assert q["patches"] == {} and "cells" not in q


# ---------------------------------------------------------------- setup view

def test_boundary_conditions_cylinder():
    bc = sv.boundary_conditions(os.path.join(FIX, "cylinder"))
    assert set(bc) == {"Ma", "p", "T", "U"}
    u = bc["U"]
    assert u["dimensions"] == "[0 1 -1 0 0 0 0]"
    assert u["internalField"].startswith("uniform")
    assert u["patches"]["inlet"]["type"] == "fixedValue"
    assert "1041.6" in u["patches"]["inlet"]["value"]
    assert u["patches"]["frontAndBack"]["type"] == "empty"
    assert bc["p"]["patches"]["outlet"]["type"]


def test_physical_summary_compressible():
    ph = sv.physical_summary(os.path.join(FIX, "cylinder"))
    assert ph["source"] == "constant/physicalProperties"
    assert ph["thermoType"]["type"] == "hePsiThermo"
    assert ph["mixture"] == {"molWeight": "28.9", "Cp": "1005", "Hf": "0", "mu": "0", "Pr": "0.7"}
    assert ph["turbulence"]["simulationType"] == "laminar"


def test_physical_summary_incompressible():
    ph = sv.physical_summary(os.path.join(FIX, "cavity"))
    assert ph["nu"] == "[0 2 -1 0 0 0 0] 0.01"


def test_control_summary():
    c = sv.control_summary(os.path.join(FIX, "cylinder"))
    assert c["application"] == "rhoCentralFoam"
    assert c["endTime"] == "0.05" and c["deltaT"] == "1e-06"
    assert c["adjustTimeStep"] == "yes" and c["maxCo"] == "0.1"
    assert c["writeInterval"] == "0.005"
    assert "functions" not in c


def test_schemes_summary():
    s = sv.schemes_summary(os.path.join(FIX, "cylinder"))
    assert s["interpolationSchemes"]["reconstruct(rho)"] == "vanLeer"
    assert s["interpolationSchemes"]["reconstruct(U)"] == "vanLeerV"
    assert s["divSchemes"]["default"] == "none"
    assert s["divSchemes"]["div(phi,(p|rho))"] == "Gauss limitedLinear 1"


def test_setup_view_shape_matches_contract():
    v = sv.setup_view(os.path.join(FIX, "cylinder"))
    assert set(v) == {"conditions", "physical", "control", "schemes"}
    json.dumps(v)  # must be JSON-serialisable for pipeline_state


def test_read_boundary():
    b = sv.read_boundary(os.path.join(FIX, "cylinder"))
    assert b["frontAndBack"]["type"] == "empty"
    assert b["cylinder"]["type"] == "wall"
    assert b["inlet"]["type"] == "patch"


def test_parse_dict_handles_nested_and_comments():
    text = """
    // comment
    a 1; /* block
    comment */ b { c "x y"; d (1 2 (3 4)); }
    e  uniform  (0 0 0) ;
    #includeEtc "caseDicts/foo"
    """
    d, _ = sv._parse_dict(sv._strip_comments(text))
    assert d["a"] == "1"
    assert d["b"] == {"c": '"x y"', "d": "(1 2 (3 4))"}
    assert d["e"] == "uniform (0 0 0)"
    assert d["#includeEtc"] == '"caseDicts/foo"'


def test_nonuniform_field_is_shortened(tmp_path):
    case = tmp_path / "c"
    (case / "0").mkdir(parents=True)
    big = "nonuniform List<scalar> 500 (" + " ".join("1.0" for _ in range(500)) + ")"
    (case / "0" / "p").write_text(
        "FoamFile { class volScalarField; object p; }\n"
        f"dimensions [1 -1 -2 0 0 0 0];\ninternalField {big};\n"
        "boundaryField { inlet { type zeroGradient; } }\n")
    bc = sv.boundary_conditions(str(case))
    assert bc["p"]["internalField"].endswith("(nonuniform)")
    assert len(bc["p"]["internalField"]) < 100


# ---------------------------------------------------------------- spec validation

def test_spec_minimal_defaults():
    assert sv.validate_spec({"field": "Ma", "kind": "contour"}) == \
        {"field": "Ma", "kind": "contour", "time": "latest"}


def test_spec_isolines_default_levels():
    assert sv.validate_spec({"field": "p", "kind": "isolines"})["levels"] == 10


def test_spec_full():
    s = sv.validate_spec({"field": "Ma", "kind": "isolines", "levels": 20.0,
                          "region": [-1.5, 1.5, -1.5, 1.5], "time": "0.04", "cmap": "viridis",
                          "unknown": 1})
    assert s == {"field": "Ma", "kind": "isolines", "levels": 20,
                 "region": [-1.5, 1.5, -1.5, 1.5], "time": 0.04, "cmap": "viridis"}


def test_spec_line_ok():
    s = sv.validate_spec({"field": "p", "kind": "line", "line": [[-3, 0], [-0.5, 0]]})
    assert s["line"] == [[-3.0, 0.0], [-0.5, 0.0]]


@pytest.mark.parametrize("spec,needle", [
    ("not a dict", "JSON object"),
    ({"kind": "contour"}, "no field"),
    ({"field": "rm -rf /", "kind": "contour"}, "not a valid field"),
    ({"field": "Ma", "kind": "streamlines"}, "Unknown plot kind"),
    ({"field": "Ma", "kind": "isolines", "levels": 1}, "levels"),
    ({"field": "Ma", "kind": "isolines", "levels": 500}, "levels"),
    ({"field": "Ma", "kind": "isolines", "levels": True}, "levels"),
    ({"field": "Ma", "kind": "contour", "region": [1, 0, 0, 1]}, "x0 < x1"),
    ({"field": "Ma", "kind": "contour", "region": [0, 1, 0]}, "four numbers"),
    ({"field": "Ma", "kind": "contour", "region": [0, "a", 0, 1]}, "four numbers"),
    ({"field": "p", "kind": "line"}, "line"),
    ({"field": "p", "kind": "line", "line": [[0, 0], [0, 0]]}, "differ"),
    ({"field": "Ma", "kind": "contour", "time": -1}, "time"),
    ({"field": "Ma", "kind": "contour", "time": "yesterday"}, "time"),
    ({"field": "Ma", "kind": "contour", "cmap": "no_such_map"}, "colour map"),
    ({"field": "p", "kind": "surface", "patch": "../etc"}, "patch"),
])
def test_spec_rejections(spec, needle):
    with pytest.raises(sv.SpecError) as e:
        sv.validate_spec(spec)
    assert needle in str(e.value)


def test_available_fields_and_time_dirs():
    case = os.path.join(FIX, "cylinder")
    assert sv.time_dirs(case) == ["0"]
    assert sv.available_fields(case) == ["Ma", "T", "U", "p"]


def test_thermo_constants_for_air():
    r_gas, gamma = sv._thermo_constants(os.path.join(FIX, "cylinder"))
    assert r_gas == pytest.approx(287.7, rel=1e-3)
    assert gamma == pytest.approx(1.40, rel=1e-2)
    assert sv._thermo_constants(os.path.join(FIX, "cavity")) is None


def test_mesh_legend_skips_2d_planes_and_processors():
    types = {"inlet": "patch", "front": "empty", "axis": "wedge", "cyl": "wall",
             "procBoundary0to1": "processor", "sym": "symmetryPlane", "odd": None}
    two_d = sv.mesh_legend(types, two_d=True)
    assert [(n, t) for n, t, _ in two_d] == [("inlet", "patch"), ("cyl", "wall"), ("sym", "symmetryPlane"),
                                            ("odd", "patch")]
    assert len({c for _, _, c in two_d}) == 4
    three_d = sv.mesh_legend(types, two_d=False)
    assert [n for n, _, _ in three_d] == ["inlet", "front", "axis", "cyl", "sym", "odd"]
    many = sv.mesh_legend({f"p{i}": "patch" for i in range(40)}, two_d=False)
    assert len(many) == 40 and all(c in sv.PATCH_COLORS for _, _, c in many)


# ---------------------------------------------------------------- rendering

def _can_render():
    try:
        import pyvista  # noqa: F401
    except Exception:
        return False
    return bool(os.environ.get("DISPLAY") or shutil.which("xvfb-run")) and bool(shutil.which("blockMesh"))


needs_render = pytest.mark.skipif(not _can_render(), reason="needs pyvista + xvfb-run/DISPLAY + blockMesh")


@pytest.fixture(scope="module")
def meshed_cavity(tmp_path_factory):
    case = tmp_path_factory.mktemp("render") / "cavity"
    shutil.copytree(os.path.join(FIX, "cavity"), case)
    subprocess.run("blockMesh > log.blockMesh 2>&1", shell=True, cwd=case, check=True)
    return str(case)


@needs_render
def test_render_mesh_cavity(meshed_cavity, tmp_path):
    import step_pipeline
    out = str(tmp_path / "mesh")
    os.makedirs(out)
    payload = step_pipeline.render_subprocess("mesh", meshed_cavity, out)
    assert payload["ok"], payload
    res = payload["result"]
    assert res["two_d"] is True and res["n_cells"] == 400
    assert res["body_patches"] == []  # cavity walls are the domain itself
    assert [i["caption"] for i in res["images"]] == ["overview"]
    assert os.path.getsize(res["images"][0]["file"]) > 10_000
    # Patch colours come with a legend; the empty front/back pair is not drawn.
    assert [(e["patch"], e["type"]) for e in res["legend"]] == [("movingWall", "wall"), ("fixedWalls", "wall")]
    assert len({e["color"] for e in res["legend"]}) == 2
    import matplotlib.image as mpimg
    h, w = mpimg.imread(res["images"][0]["file"]).shape[:2]
    assert (w, h) == (1400 + 360, 1000)  # render + legend panel


@needs_render
def test_render_spec_and_readable_errors(meshed_cavity, tmp_path):
    import step_pipeline
    out = str(tmp_path / "spec")
    os.makedirs(out)
    ok = step_pipeline.render_subprocess("spec", meshed_cavity, out,
                                         {"field": "p", "kind": "contour", "levels": 8})
    assert ok["ok"], ok
    assert os.path.isfile(ok["result"]["images"][0]["file"])
    missing = step_pipeline.render_subprocess("spec", meshed_cavity, out, {"field": "Ma", "kind": "contour"})
    assert missing["ok"] is False and missing["user_error"] is True
    assert "Available fields" in missing["error"]
    flat = step_pipeline.render_subprocess("spec", meshed_cavity, out, {"field": "p", "kind": "isolines"})
    assert flat["ok"] is False and "uniform" in flat["error"]
    outside = step_pipeline.render_subprocess("spec", meshed_cavity, out,
                                              {"field": "p", "kind": "contour", "region": [5, 6, 5, 6]})
    assert outside["ok"] is False and "outside the domain" in outside["error"]
    line = step_pipeline.render_subprocess("spec", meshed_cavity, out,
                                           {"field": "U", "kind": "line", "line": [[0.0, 0.05], [0.1, 0.05]]})
    assert line["ok"], line
    surf = step_pipeline.render_subprocess("spec", meshed_cavity, out,
                                           {"field": "p", "kind": "surface", "patch": "movingWall"})
    assert surf["ok"], surf
