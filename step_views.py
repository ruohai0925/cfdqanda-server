"""Deterministic views for the step-by-step controlled mode (v2).

Nothing in this module calls a language model. It turns an OpenFOAM case into
the data the student reviews at each checkpoint (docs/active/step-mode-contract.md §3):

  mesh_quality(log_text)     checkMesh log      -> quality table
  boundary_conditions(case)  0/*                -> per-field, per-patch conditions
  physical_summary(case)     constant/*Properties
  control_summary(case)      system/controlDict -> key run controls
  schemes_summary(case)      system/fvSchemes
  setup_view(case)           all four of the above, as stored in steps.setup
  validate_spec(spec)        plot spec (contract §5) -> normalized spec or SpecError
  render_mesh / render_default_fields / render_spec   PNG images (pyvista + matplotlib)

The parsers are pure Python. Rendering imports pyvista lazily and needs an X
server: the worker runs this file as a subprocess under `xvfb-run` (see the CLI
at the bottom), so a crash inside VTK cannot take the worker down.
"""

import json
import math
import os
import re
import sys

# --------------------------------------------------------------------------
# OpenFOAM dictionary parsing (minimal; values stay strings)
# --------------------------------------------------------------------------

_NUM = r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)"


def _strip_comments(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def _parse_dict(text, i=0):
    """Parse an OpenFOAM dictionary body. Returns (dict, end_index).

    Sub-dictionaries become dicts; every other entry is kept as a whitespace-
    normalized string ("uniform (0 0 0)", "Gauss linear"). Directives such as
    #include are kept as keys with their argument as value.
    """
    out, n = {}, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        if text[i] == "}":
            return out, i + 1
        if text[i] == ";":
            i += 1
            continue
        m = re.match(r'("[^"]*"|[^\s{};]+)', text[i:])
        if not m:
            i += 1
            continue
        key = m.group(1)
        i += m.end()
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == "{":
            sub, i = _parse_dict(text, i + 1)
            out[key] = sub
            continue
        if key.startswith("#"):
            # Directive: value runs to end of line
            j = text.find("\n", i)
            j = n if j < 0 else j
            out[key] = " ".join(text[i:j].split())
            i = j
            continue
        depth, j = 0, i
        while j < n:
            c = text[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c == ";" and depth <= 0:
                break
            elif c == "}" and depth <= 0:
                break
            j += 1
        out[key] = " ".join(text[i:j].split())
        i = j + 1 if j < n and text[j] == ";" else j
    return out, i


def read_foam_dict(path):
    """Read an OpenFOAM dictionary file; returns {} when missing/unreadable."""
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    d, _ = _parse_dict(_strip_comments(text))
    d.pop("FoamFile", None)
    return d


def _short(value, limit=120):
    s = str(value)
    if len(s) <= limit:
        return s
    if s.startswith("nonuniform"):
        return s[:60] + " ... (nonuniform)"
    return s[:limit - 4] + " ..."


# --------------------------------------------------------------------------
# checkMesh
# --------------------------------------------------------------------------

def mesh_quality(log_text):
    """Parse a checkMesh log into the quality dict of contract §3 steps.mesh.quality."""
    q = {"checks_failed": [], "patches": {}}
    for key, pat in [("points", r"^\s*points:\s+(\d+)"), ("faces", r"^\s*faces:\s+(\d+)"),
                     ("cells", r"^\s*cells:\s+(\d+)")]:
        m = re.search(pat, log_text, re.M)
        if m:
            q[key] = int(m.group(1))
    m = re.search(r"Mesh non-orthogonality Max:\s*" + _NUM + r"\s+average:\s*" + _NUM, log_text)
    if m:
        q["non_orthogonality_max"] = float(m.group(1))
        q["non_orthogonality_avg"] = float(m.group(2))
    m = re.search(r"Max skewness\s*=\s*" + _NUM, log_text)
    if m:
        q["skewness_max"] = float(m.group(1))
    m = re.search(r"Max aspect ratio\s*[=:]\s*" + _NUM, log_text)
    if m:
        q["aspect_ratio_max"] = float(m.group(1))
    m = re.search(r"Minimum face area\s*=\s*" + _NUM + r"\.\s*Maximum face area\s*=\s*" + _NUM, log_text)
    if m:
        q["face_area_min"], q["face_area_max"] = float(m.group(1)), float(m.group(2))
    m = re.search(r"Min volume\s*=\s*" + _NUM + r"\.\s*Max volume\s*=\s*" + _NUM, log_text)
    if m:
        q["cell_volume_min"], q["cell_volume_max"] = float(m.group(1)), float(m.group(2))
    m = re.search(r"Overall domain bounding box\s*\(([^)]*)\)\s*\(([^)]*)\)", log_text)
    if m:
        try:
            lo = [float(v) for v in m.group(1).split()]
            hi = [float(v) for v in m.group(2).split()]
            if len(lo) == 3 and len(hi) == 3:
                q["bounding_box"] = [lo, hi]
        except ValueError:
            pass
    m = re.search(r"Mesh has (\d) geometric \(non-empty/wedge\) directions", log_text)
    if m:
        q["geometric_directions"] = int(m.group(1))
    m = re.search(r"Mesh has (\d) solution \(non-empty\) directions", log_text)
    if m:
        q["solution_directions"] = int(m.group(1))
    sec = re.search(r"Checking patch topology for multiply connected surfaces\.\.\.\n(.*?)\n\s*\n",
                    log_text, re.S)
    if sec:
        for line in sec.group(1).splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
                q["patches"][parts[0]] = {"faces": int(parts[1]), "points": int(parts[2]),
                                          "surface": " ".join(parts[3:])}
    q["checks_failed"] = [ln.strip() for ln in log_text.splitlines() if ln.strip().startswith("***")]
    if re.search(r"^\s*Mesh OK\.", log_text, re.M):
        q["verdict"] = "Mesh OK"
    else:
        m = re.search(r"Failed (\d+) mesh checks", log_text)
        q["verdict"] = f"Failed {m.group(1)} mesh checks" if m else "unknown"
    return q


# --------------------------------------------------------------------------
# Setup view: 0/, constant/, system/
# --------------------------------------------------------------------------

def _is_time_name(name):
    try:
        float(name)
        return True
    except ValueError:
        return False


def boundary_conditions(case):
    """0/<field> -> {"dimensions", "internalField", "patches": {patch: {key: value}}}."""
    zero = os.path.join(case, "0")
    res = {}
    if not os.path.isdir(zero):
        return res
    for name in sorted(os.listdir(zero)):
        path = os.path.join(zero, name)
        if not os.path.isfile(path) or name.startswith(".") or name.endswith((".orig", "~")):
            continue
        try:
            d = read_foam_dict(path)
        except Exception as e:  # malformed file: show the problem instead of failing the view
            res[name] = {"error": f"could not parse: {e}"}
            continue
        if "boundaryField" not in d and "internalField" not in d:
            continue
        bf = d.get("boundaryField", {})
        patches = {}
        if isinstance(bf, dict):
            for patch, entry in bf.items():
                if isinstance(entry, dict):
                    patches[patch] = {k: (_short(v) if not isinstance(v, dict) else v)
                                      for k, v in entry.items()}
        dims = re.sub(r"\s*\]", "]", re.sub(r"\[\s*", "[", d.get("dimensions", "")))
        res[name] = {"dimensions": dims,
                     "internalField": _short(d.get("internalField", "")),
                     "patches": patches}
    return res


def _leaf_values(d, out):
    for k, v in d.items():
        if isinstance(v, dict):
            _leaf_values(v, out)
        else:
            out[k] = v
    return out


def physical_summary(case):
    """Physical properties: thermoType dict + flattened mixture leaves, or transport scalars.

    OpenFOAM 10 uses constant/physicalProperties; older generated cases may
    still carry thermophysicalProperties / transportProperties.
    """
    const = os.path.join(case, "constant")
    out = {}
    for name in ("physicalProperties", "thermophysicalProperties", "transportProperties"):
        d = read_foam_dict(os.path.join(const, name))
        if not d:
            continue
        out.setdefault("source", f"constant/{name}")
        for k, v in d.items():
            if k == "mixture" and isinstance(v, dict):
                out["mixture"] = _leaf_values(v, {})
            elif isinstance(v, dict):
                out[k] = _leaf_values(v, {}) if k != "thermoType" else dict(v)
            else:
                out[k] = _short(v)
        break
    mt = read_foam_dict(os.path.join(const, "momentumTransport")) or \
        read_foam_dict(os.path.join(const, "turbulenceProperties"))
    if mt:
        turb = {"simulationType": mt.get("simulationType", "")}
        for sub in ("RAS", "LES"):
            if isinstance(mt.get(sub), dict):
                model = mt[sub].get("model") or mt[sub].get(f"{sub}Model")
                if model:
                    turb["model"] = model
        out["turbulence"] = turb
    g = read_foam_dict(os.path.join(const, "g"))
    if g.get("value"):
        out["g"] = g["value"]
    return out


CONTROL_KEYS = ("application", "startFrom", "startTime", "endTime", "deltaT", "adjustTimeStep",
                "maxCo", "maxDeltaT", "writeControl", "writeInterval")


def control_summary(case):
    d = read_foam_dict(os.path.join(case, "system", "controlDict"))
    return {k: d[k] for k in CONTROL_KEYS if k in d and not isinstance(d[k], dict)}


def schemes_summary(case):
    d = read_foam_dict(os.path.join(case, "system", "fvSchemes"))
    return {k: v for k, v in d.items() if not k.startswith("#")}


def setup_view(case):
    """steps.setup payload (without iteration/status): conditions, physical, control, schemes."""
    return {"conditions": boundary_conditions(case),
            "physical": physical_summary(case),
            "control": control_summary(case),
            "schemes": schemes_summary(case)}


def read_boundary(case):
    """constant/polyMesh/boundary -> {patch: {type, nFaces, ...}}."""
    path = os.path.join(case, "constant", "polyMesh", "boundary")
    with open(path, errors="replace") as f:
        t = _strip_comments(f.read())
    t = re.sub(r"FoamFile\s*\{.*?\}", "", t, flags=re.S)
    i, j = t.index("("), t.rindex(")")
    d, _ = _parse_dict(t[i + 1:j])
    return {k: v for k, v in d.items() if isinstance(v, dict)}


def time_dirs(case):
    """Numeric time directory names sorted by value (strings as on disk)."""
    try:
        names = [n for n in os.listdir(case) if _is_time_name(n) and os.path.isdir(os.path.join(case, n))]
    except OSError:
        return []
    return sorted(names, key=float)


def available_fields(case, time="latest"):
    """Field file names in a time directory (latest by default)."""
    times = time_dirs(case)
    if not times:
        return []
    t = times[-1] if time == "latest" else min(times, key=lambda n: abs(float(n) - float(time)))
    d = os.path.join(case, t)
    return sorted(n for n in os.listdir(d)
                  if os.path.isfile(os.path.join(d, n)) and not n.startswith(".") and "." not in n)


# --------------------------------------------------------------------------
# Plot spec (contract §5)
# --------------------------------------------------------------------------

SPEC_KINDS = ("contour", "isolines", "line", "surface")
SPEC_KEYS = ("field", "kind", "levels", "region", "line", "time", "cmap", "patch")
ALLOWED_CMAPS = ("turbo", "viridis", "plasma", "inferno", "magma", "cividis", "jet", "coolwarm",
                 "rainbow", "seismic", "RdBu", "RdBu_r", "Spectral", "gray", "bone", "hot",
                 "Blues", "Reds", "Greens", "Greys", "YlOrRd", "terrain")


class SpecError(ValueError):
    """A plot spec that cannot be drawn; the message is shown to the student."""


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_spec(spec):
    """Validate and normalize a plot spec. Raises SpecError with a readable message."""
    if not isinstance(spec, dict):
        raise SpecError("The plot description must be a JSON object.")
    out = {}
    field = spec.get("field")
    if not isinstance(field, str) or not field.strip():
        raise SpecError("The plot description has no field to plot.")
    field = field.strip()
    if len(field) > 40 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:|()]*", field):
        raise SpecError(f"'{field[:40]}' is not a valid field name.")
    out["field"] = field
    kind = spec.get("kind", "contour")
    if kind not in SPEC_KINDS:
        raise SpecError(f"Unknown plot kind '{kind}'. Use one of: {', '.join(SPEC_KINDS)}.")
    out["kind"] = kind
    if spec.get("levels") is not None:
        lv = spec["levels"]
        if isinstance(lv, float) and lv.is_integer():
            lv = int(lv)
        if not isinstance(lv, int) or isinstance(lv, bool) or not 2 <= lv <= 100:
            raise SpecError("levels must be a whole number between 2 and 100.")
        out["levels"] = lv
    elif kind == "isolines":
        out["levels"] = 10
    if spec.get("region") is not None:
        r = spec["region"]
        if not (isinstance(r, (list, tuple)) and len(r) == 4 and all(_finite(v) for v in r)):
            raise SpecError("region must be [x0, x1, y0, y1] with four numbers.")
        x0, x1, y0, y1 = (float(v) for v in r)
        if not (x0 < x1 and y0 < y1):
            raise SpecError("region must satisfy x0 < x1 and y0 < y1.")
        out["region"] = [x0, x1, y0, y1]
    if kind == "line" or spec.get("line") is not None:
        ln = spec.get("line")
        ok = (isinstance(ln, (list, tuple)) and len(ln) == 2
              and all(isinstance(p, (list, tuple)) and len(p) in (2, 3) and all(_finite(v) for v in p)
                      for p in ln))
        if not ok:
            raise SpecError("A line plot needs line = [[x0, y0], [x1, y1]] with numbers.")
        p0, p1 = [[float(v) for v in p] for p in ln]
        if p0[:2] == p1[:2]:
            raise SpecError("The two end points of the line must differ.")
        out["line"] = [p0, p1]
    t = spec.get("time", "latest")
    if t is None or t == "latest":
        out["time"] = "latest"
    elif _finite(t) and t >= 0:
        out["time"] = float(t)
    elif isinstance(t, str):
        try:
            tv = float(t)
        except ValueError:
            raise SpecError("time must be \"latest\" or a non-negative number.")
        if not (math.isfinite(tv) and tv >= 0):
            raise SpecError("time must be \"latest\" or a non-negative number.")
        out["time"] = tv
    else:
        raise SpecError("time must be \"latest\" or a non-negative number.")
    if spec.get("cmap") is not None:
        cm = spec["cmap"]
        if cm not in ALLOWED_CMAPS:
            raise SpecError(f"Unknown colour map '{str(cm)[:30]}'. Try one of: {', '.join(ALLOWED_CMAPS[:8])}.")
        out["cmap"] = cm
    if spec.get("patch") is not None:
        p = spec["patch"]
        if not isinstance(p, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", p):
            raise SpecError("patch must be a patch name from the mesh.")
        out["patch"] = p
    return out


# --------------------------------------------------------------------------
# Rendering (pyvista; needs a display -> run under xvfb-run)
# --------------------------------------------------------------------------

BODY_U_TYPES = {"noSlip", "slip", "movingWallVelocity", "partialSlip"}
DEFAULT_FIELDS = ("Ma", "p", "T", "U")
FIELD_LABELS = {"Ma": "Mach number", "p": "p [Pa]", "T": "T [K]", "U": "|U| [m/s]",
                "rho": "rho [kg/m^3]", "p_rgh": "p_rgh [Pa]", "k": "k", "nut": "nut"}
R_UNIVERSAL = 8314.462618


class RenderError(RuntimeError):
    """Rendering failed in a way the student should hear about."""


def _load(case, time=None):
    import pyvista as pv
    foam = os.path.join(case, "case.foam")
    if not os.path.exists(foam):
        open(foam, "a").close()
    reader = pv.OpenFOAMReader(foam)
    tv = list(reader.time_values)
    if tv:
        if time == "latest":
            t = tv[-1]
        elif time is None:
            t = tv[0]
        else:
            t = min(tv, key=lambda v: abs(v - float(time)))
        reader.set_active_time_value(t)
    data = reader.read()
    return data, (reader.active_time_value if tv else 0.0)


def _boundary_block(data, patch):
    if "boundary" not in data.keys():
        return None
    b = data["boundary"]
    return b[patch] if patch in b.keys() else None


def _geometry(case, data):
    bnd = read_boundary(case)
    types = {k: v.get("type") for k, v in bnd.items()}
    two_d = any(t in ("empty", "wedge") for t in types.values())
    u_patches = boundary_conditions(case).get("U", {}).get("patches", {})
    walls = [k for k, t in types.items()
             if t == "wall" or u_patches.get(k, {}).get("type") in BODY_U_TYPES]
    b = data["internalMesh"].bounds
    body = []
    for w in walls:
        blk = _boundary_block(data, w)
        if blk is None or blk.n_cells == 0:
            continue
        wb = blk.bounds
        # A "body" is a wall clearly smaller than the domain (a cavity's walls are the domain).
        if (wb[1] - wb[0]) < 0.5 * (b[1] - b[0]) and (wb[3] - wb[2]) < 0.5 * (b[3] - b[2]):
            body.append(w)
    return {"two_d": two_d, "walls": walls, "body": body, "bounds": b, "types": types}


def _body_box(data, body, b, pad_factor=0.8):
    wb = [_boundary_block(data, w).bounds for w in body]
    x0, x1 = min(w[0] for w in wb), max(w[1] for w in wb)
    y0, y1 = min(w[2] for w in wb), max(w[3] for w in wb)
    pad = pad_factor * max(x1 - x0, y1 - y0, 1e-9)
    return (x0 - pad, x1 + pad, y0 - pad, y1 + pad, b[4], b[5])


def _plotter():
    import pyvista as pv
    pl = pv.Plotter(off_screen=True, window_size=(1400, 1000))
    pl.set_background("white")
    return pl


def _finish(pl, two_d, bounds, path, title=None, legend=None):
    """Frame the view and write the PNG; `legend` [(patch, type, colour)] adds a side panel."""
    if title:
        pl.add_text(title, position="upper_left", font_size=12, color="black")
    if two_d:
        pl.view_xy()
    if bounds:
        pl.reset_camera(bounds=bounds)
    else:
        pl.reset_camera()
    if legend is None:
        pl.screenshot(path)
        pl.close()
        return path
    img = pl.screenshot(return_img=True)
    pl.close()
    return _save_with_legend(img, path, legend)


def _thermo_constants(case):
    """(R, gamma) for a perfect gas with constant Cp/Cv, or None."""
    phys = physical_summary(case)
    mix = phys.get("mixture") or {}
    try:
        mw = float(mix["molWeight"])
        r_gas = R_UNIVERSAL / mw
        if "Cp" in mix:
            cp = float(mix["Cp"])
            return r_gas, cp / (cp - r_gas)
        if "Cv" in mix:
            cv = float(mix["Cv"])
            return r_gas, (cv + r_gas) / cv
    except (KeyError, ValueError, ZeroDivisionError):
        return None
    return None


def _scalar(mesh, field, case=None):
    """Return the cell-data array name holding `field` on `mesh`, deriving it when needed.

    Supports plain scalars, vector magnitude (U -> |U|), components (Ux/U_x),
    and Ma from U and T for a perfect gas when the case writes no Ma field.
    Returns None if the field cannot be provided.
    """
    import numpy as np
    cd = mesh.cell_data
    if field in cd.keys():
        arr = np.asarray(cd[field])
        if arr.ndim == 2 and arr.shape[1] == 3:
            name = f"|{field}|"
            cd[name] = np.linalg.norm(arr, axis=1)
            return name
        return field
    m = re.fullmatch(r"([A-Za-z]+)_?([xyz])", field)
    if m and m.group(1) in cd.keys():
        arr = np.asarray(cd[m.group(1)])
        if arr.ndim == 2 and arr.shape[1] == 3:
            cd[field] = arr[:, "xyz".index(m.group(2))]
            return field
    if field in ("magU", "mag(U)", "Umag", "U_mag") and "U" in cd.keys():
        return _scalar(mesh, "U")
    if field == "Ma" and case and "U" in cd.keys() and "T" in cd.keys():
        consts = _thermo_constants(case)
        if consts:
            r_gas, gamma = consts
            u = np.linalg.norm(np.asarray(cd["U"]), axis=1)
            t = np.clip(np.asarray(cd["T"]), 1e-6, None)
            cd["Ma"] = u / np.sqrt(gamma * r_gas * t)
            return "Ma"
    return None


def _field_names(mesh):
    names = []
    for k in mesh.cell_data.keys():
        if k.startswith("|") or k == "vtkOriginalCellIds":
            continue
        names.append(k)
    return names


# Distinct, print-friendly patch colours (Tableau 10, then a few extras).
PATCH_COLORS = ("#1f77b4", "#d62728", "#2ca02c", "#ff7f0e", "#9467bd", "#8c564b",
                "#e377c2", "#17becf", "#bcbd22", "#7f7f7f", "#393b79", "#637939",
                "#8c6d31", "#843c39", "#7b4173", "#3182bd")
LEGEND_MAX = 16
# 2D cases: front/back planes cover the whole view; they are not boundaries the student reviews.
HIDDEN_2D_PATCH_TYPES = ("empty", "wedge")


def mesh_legend(types, two_d):
    """[(patch, type, colour)] for the mesh images, in constant/polyMesh/boundary order."""
    out = []
    for name, ptype in types.items():
        ptype = ptype or "patch"
        if ptype.startswith("processor") or (two_d and ptype in HIDDEN_2D_PATCH_TYPES):
            continue
        out.append((name, ptype, PATCH_COLORS[len(out) % len(PATCH_COLORS)]))
    return out


def _save_with_legend(img, path, legend):
    """Write the rendered image with a 'Boundary patches' legend panel on its right."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    h, w = img.shape[:2]
    panel = 360
    dpi = 100
    fig = plt.figure(figsize=((w + panel) / dpi, h / dpi), dpi=dpi)
    frac = w / (w + panel)
    ax = fig.add_axes([0, 0, frac, 1])
    ax.imshow(img)
    ax.axis("off")
    shown = legend[:LEGEND_MAX]
    handles = [Line2D([0], [0], color=c, lw=5, label=f"{name}  ({ptype})") for name, ptype, c in shown]
    if len(legend) > LEGEND_MAX:
        handles.append(Line2D([0], [0], color="white", lw=0, label=f"... {len(legend) - LEGEND_MAX} more"))
    if handles:
        fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(frac + 0.005, 0.97),
                   frameon=False, fontsize=13, title="Boundary patches", title_fontsize=14,
                   alignment="left")
    fig.savefig(path, dpi=dpi, facecolor="white")
    plt.close(fig)
    return path


def _patch_trace(blk, origin):
    """A 2D case's patch seen edge-on: its trace on the mid-plane, drawn as a thick line."""
    try:
        seg = blk.slice(normal="z", origin=origin)
        if seg.n_points:
            return seg
    except Exception:
        pass
    return blk


def render_mesh(case, out_dir):
    """Mesh overview + near-body zoom, patches coloured with a legend.

    Returns {"images": [{"file", "caption"}], "legend": [{"patch", "type", "color"}], ...}."""
    os.makedirs(out_dir, exist_ok=True)
    data, _ = _load(case)
    g = _geometry(case, data)
    internal = data["internalMesh"]
    present = {n for n in g["types"]
               if _boundary_block(data, n) is not None and _boundary_block(data, n).n_cells}
    legend = [e for e in mesh_legend(g["types"], g["two_d"]) if e[0] in present]
    shots = []
    views = [("mesh_overview.png", "overview", None)]
    if g["body"]:
        views.append(("mesh_near_body.png", "near body", _body_box(data, g["body"], g["bounds"])))
    view = internal.slice(normal="z") if g["two_d"] else internal.extract_surface()
    for fname, caption, bounds in views:
        pl = _plotter()
        if g["two_d"]:
            pl.add_mesh(view, style="wireframe", color="#334155", line_width=0.6)
        elif not legend:
            pl.add_mesh(view, color="#e2e8f0", show_edges=True, edge_color="#334155", line_width=0.4,
                        opacity=0.35)
        for name, _ptype, color in legend:
            blk = _boundary_block(data, name)
            wall = name in g["walls"]
            if g["two_d"]:
                pl.add_mesh(_patch_trace(blk, internal.center), color=color,
                            line_width=5 if wall else 4)
            else:
                # 3D: the patches are the hull. Flat colours so they match the legend; outer
                # patches translucent so a body inside stays visible.
                pl.add_mesh(blk, color=color, show_edges=True, edge_color="#334155", line_width=0.4,
                            opacity=1.0 if wall else 0.3, lighting=False)
        title = f"{internal.n_cells} cells" + ("" if caption == "overview" else " (near body)")
        shots.append({"file": _finish(pl, g["two_d"], bounds, os.path.join(out_dir, fname), title, legend),
                      "caption": caption})
    body_bounds = None
    if g["body"]:
        wb = [_boundary_block(data, w).bounds for w in g["body"]]
        body_bounds = [min(w[0] for w in wb), max(w[1] for w in wb),
                       min(w[2] for w in wb), max(w[3] for w in wb)]
    return {"images": shots, "two_d": g["two_d"], "wall_patches": g["walls"],
            "body_patches": g["body"], "body_bounds": body_bounds, "n_cells": internal.n_cells,
            "legend": [{"patch": n, "type": t, "color": c} for n, t, c in legend]}


def _region_bounds(spec_region, b):
    if not spec_region:
        return None
    x0, x1, y0, y1 = spec_region
    return (x0, x1, y0, y1, b[4], b[5])


def _check_region(region, b):
    if region and (region[1] < b[0] or region[0] > b[1] or region[3] < b[2] or region[2] > b[3]):
        raise RenderError(
            f"The region {region} lies outside the domain "
            f"(x {b[0]:g}..{b[1]:g}, y {b[2]:g}..{b[3]:g}).")


def _missing_field(field, internal):
    have = ", ".join(_field_names(internal)) or "none"
    return RenderError(f"Field '{field}' is not available at this time. Available fields: {have}.")


def _label(field, time):
    return f"{FIELD_LABELS.get(field, field)}   t = {time:g} s"


def _contour(case, out_dir, spec, data, time, g, fname, bounds_override=None):
    internal = data["internalMesh"]
    key = _scalar(internal, spec["field"], case)
    if key is None:
        raise _missing_field(spec["field"], internal)
    view = internal.slice(normal="z")
    bounds = bounds_override or _region_bounds(spec.get("region"), g["bounds"])
    if bounds:
        # Clip to the zoom box so the title and colour bar sit on white, and the
        # colour range reflects what is shown.
        view = view.clip_box(bounds, invert=False)
        if view.n_cells == 0:
            raise RenderError("Nothing to draw inside the requested region.")
    pl = _plotter()
    kw = {}
    if spec.get("levels"):
        kw["n_colors"] = spec["levels"]
    pl.add_mesh(view, scalars=key, cmap=spec.get("cmap", "turbo"), preference="cell",
                scalar_bar_args={"title": FIELD_LABELS.get(spec["field"], spec["field"]),
                                 "color": "black", "vertical": True}, **kw)
    for w in g["body"]:
        pl.add_mesh(_boundary_block(data, w), color="black", line_width=3)
    return _finish(pl, True, bounds, os.path.join(out_dir, fname), _label(spec["field"], time))


def _isolines(case, out_dir, spec, data, time, g, fname):
    import numpy as np
    internal = data["internalMesh"]
    key = _scalar(internal, spec["field"], case)
    if key is None:
        raise _missing_field(spec["field"], internal)
    sl = internal.slice(normal="z").cell_data_to_point_data()
    bounds = _region_bounds(spec.get("region"), g["bounds"])
    if bounds:
        sl = sl.clip_box(bounds, invert=False)
    if sl.n_points == 0:
        raise RenderError("Nothing to draw inside the requested region.")
    vals = np.asarray(sl.point_data[key])
    lo, hi = float(np.nanmin(vals)), float(np.nanmax(vals))
    if not hi > lo:
        raise RenderError(f"'{spec['field']}' is uniform ({lo:g}) in this region; no isolines to draw.")
    lines = sl.contour(isosurfaces=spec.get("levels", 10), scalars=key)
    pl = _plotter()
    pl.add_mesh(sl.outline(), color="#94a3b8", line_width=1)
    if lines.n_points:
        pl.add_mesh(lines, scalars=key, cmap=spec.get("cmap", "turbo"), line_width=2,
                    scalar_bar_args={"title": FIELD_LABELS.get(spec["field"], spec["field"]),
                                     "color": "black", "vertical": True})
    for w in g["body"]:
        pl.add_mesh(_boundary_block(data, w), color="black", line_width=3)
    return _finish(pl, True, bounds, os.path.join(out_dir, fname),
                   f"{spec.get('levels', 10)} isolines of {_label(spec['field'], time)}")


def _plot_xy(path, x, y, xlabel, ylabel, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(9, 5.5), dpi=120)
    ax.plot(x, y, color="#1d4ed8", linewidth=1.8)
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def _line(case, out_dir, spec, data, time, g, fname):
    import numpy as np
    internal = data["internalMesh"]
    key = _scalar(internal, spec["field"], case)
    if key is None:
        raise _missing_field(spec["field"], internal)
    b = g["bounds"]
    zc = 0.5 * (b[4] + b[5])
    p0, p1 = spec["line"]
    a = (p0[0], p0[1], p0[2] if len(p0) == 3 else zc)
    c = (p1[0], p1[1], p1[2] if len(p1) == 3 else zc)
    sampled = internal.cell_data_to_point_data().sample_over_line(a, c, resolution=1000)
    vals = np.asarray(sampled.point_data[key], dtype=float)
    if "vtkValidPointMask" in sampled.point_data.keys():
        vals[np.asarray(sampled.point_data["vtkValidPointMask"]) == 0] = np.nan
    if np.all(np.isnan(vals)):
        raise RenderError("The line does not pass through the flow domain.")
    dist = np.linalg.norm(sampled.points - np.asarray(a), axis=1)
    title = (f"{FIELD_LABELS.get(spec['field'], spec['field'])} along "
             f"({a[0]:g}, {a[1]:g}) -> ({c[0]:g}, {c[1]:g}),  t = {time:g} s")
    return _plot_xy(os.path.join(out_dir, fname), dist, vals, "distance along line [m]",
                    FIELD_LABELS.get(spec["field"], spec["field"]), title)


def _surface(case, out_dir, spec, data, time, g, fname):
    import numpy as np
    patch = spec.get("patch") or (g["body"][0] if g["body"] else (g["walls"][0] if g["walls"] else None))
    if not patch:
        raise RenderError("This case has no wall patch to plot along.")
    blk = _boundary_block(data, patch)
    if blk is None or blk.n_cells == 0:
        raise RenderError(f"Patch '{patch}' not found. Patches: {', '.join(g['types'])}.")
    key = _scalar(blk, spec["field"], case)
    if key is None:
        raise _missing_field(spec["field"], blk)
    centers = blk.cell_centers().points
    vals = np.asarray(blk.cell_data[key], dtype=float)
    wb, b = blk.bounds, g["bounds"]
    closed_body = patch in g["body"]
    if closed_body:
        xc, yc = 0.5 * (wb[0] + wb[1]), 0.5 * (wb[2] + wb[3])
        # Angle measured from the upstream (-x) stagnation point, counter-clockwise.
        x = np.degrees(np.arctan2(centers[:, 1] - yc, -(centers[:, 0] - xc)))
        xlabel = "angle from upstream stagnation point [deg]"
    else:
        x = centers[:, 0]
        xlabel = "x [m]"
    order = np.argsort(x)
    title = f"{FIELD_LABELS.get(spec['field'], spec['field'])} on patch '{patch}',  t = {time:g} s"
    return _plot_xy(os.path.join(out_dir, fname), x[order], vals[order], xlabel,
                    FIELD_LABELS.get(spec["field"], spec["field"]), title)


def _safe_name(s):
    return re.sub(r"[^A-Za-z0-9_]+", "_", s).strip("_") or "field"


def render_spec(case, out_dir, spec):
    """Draw one validated plot spec. Returns {"images": [{"file", "caption", "spec"}], "time"}."""
    spec = validate_spec(spec)
    os.makedirs(out_dir, exist_ok=True)
    data, time = _load(case, spec["time"])
    g = _geometry(case, data)
    _check_region(spec.get("region"), g["bounds"])
    base = _safe_name(spec["field"])
    kind = spec["kind"]
    if kind == "contour":
        path = _contour(case, out_dir, spec, data, time, g, f"{base}_contour.png")
    elif kind == "isolines":
        path = _isolines(case, out_dir, spec, data, time, g, f"{base}_isolines.png")
    elif kind == "line":
        path = _line(case, out_dir, spec, data, time, g, f"{base}_line.png")
    else:
        path = _surface(case, out_dir, spec, data, time, g, f"{base}_surface.png")
    caption = f"{spec['field']} {kind}"
    return {"images": [{"file": path, "caption": caption, "spec": spec}], "time": time}


def render_default_fields(case, out_dir, fields=DEFAULT_FIELDS):
    """Default viz: overview (+ near body) contour for each of Ma, p, T, U present at the latest time."""
    os.makedirs(out_dir, exist_ok=True)
    data, time = _load(case, "latest")
    g = _geometry(case, data)
    internal = data["internalMesh"]
    images, skipped = [], []
    for field in fields:
        if _scalar(internal, field, case) is None:
            skipped.append(field)
            continue
        spec = {"field": field, "kind": "contour", "time": "latest"}
        path = _contour(case, out_dir, spec, data, time, g, f"{field}_overview.png")
        images.append({"file": path, "caption": field, "spec": spec})
        if g["body"]:
            path = _contour(case, out_dir, spec, data, time, g, f"{field}_near_body.png",
                            bounds_override=_body_box(data, g["body"], g["bounds"], 1.2))
            images.append({"file": path, "caption": f"{field} (near body)", "spec": spec})
    return {"images": images, "time": time, "skipped": skipped,
            "available": _field_names(internal)}


# --------------------------------------------------------------------------
# CLI (the worker runs this under xvfb-run; result JSON goes to --result)
# --------------------------------------------------------------------------

def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="step-mode renderer")
    ap.add_argument("command", choices=["mesh", "viz-default", "spec"])
    ap.add_argument("--case", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--result", required=True)
    ap.add_argument("--spec", default=None, help="plot spec as JSON text")
    args = ap.parse_args(argv)
    try:
        if args.command == "mesh":
            res = render_mesh(args.case, args.out)
        elif args.command == "viz-default":
            res = render_default_fields(args.case, args.out)
        else:
            res = render_spec(args.case, args.out, json.loads(args.spec or "{}"))
        payload = {"ok": True, "result": res}
    except (SpecError, RenderError) as e:
        payload = {"ok": False, "error": str(e), "user_error": True}
    except Exception as e:  # unexpected: report, the worker decides what to show
        payload = {"ok": False, "error": f"{type(e).__name__}: {e}", "user_error": False}
    with open(args.result, "w") as f:
        json.dump(payload, f, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
