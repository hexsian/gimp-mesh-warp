#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Mesh Warp & Transform Presets Plugin for GIMP 3.0 / 3.2+
=========================================================
Heavy lifting (preview warp, RBF, resample, smooth) is done in C
(mesh-warp.c -> mesh-warp.so / mesh-warp.dll) and called via ctypes.
Python handles only the UI, state and event dispatch. Overlays stay in Cairo.
Split Warp: grid lines may be inserted anywhere (non-uniform source lines).
No NumPy needed: grids are flat ctypes double arrays [x0,y0,x1,y1,...] and
pixel buffers are Cairo surfaces handed to C by address.

Author: Antigravity
License: GNU General Public License v3 or later
"""

import math
import os
import sys
import json
import ctypes
import time
import traceback

import gi
gi.require_version('Gimp', '3.0')
gi.require_version('GimpUi', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Gegl', '0.4')

from gi.repository import Gimp, GimpUi, Gtk, Gdk, Gegl, GLib, GObject, Gio

try:
    import cairo
except ImportError:
    from gi.repository import cairo

# ---------------------------------------------------------------------------
# Load C core
# ---------------------------------------------------------------------------

def _core_names():
    if os.name == "nt":
        return ["mesh-warp.dll"]
    if sys.platform == "darwin":
        return ["mesh-warp.so", "mesh-warp.dylib"]
    return ["mesh-warp.so"]


def _core_dirs():
    here = os.path.dirname(os.path.realpath(__file__))
    dirs = [here]
    try:
        gud = GLib.get_user_data_dir()
        dirs.append(os.path.join(gud, "gegl-0.4", "plug-ins"))
    except Exception:
        pass
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA")
        if la:
            dirs.append(os.path.join(la, "gegl-0.4", "plug-ins"))
    seen, out = set(), []
    for d in dirs:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _load_core():
    for d in _core_dirs():
        for name in _core_names():
            path = os.path.join(d, name)
            if not os.path.exists(path):
                continue
            if hasattr(os, "add_dll_directory"):      # Windows: let deps next to the DLL resolve
                try:
                    os.add_dll_directory(d)
                except Exception:
                    pass
            return ctypes.CDLL(path)
    raise RuntimeError(
        "%s not found in the plugin folder or gegl-0.4/plug-ins." % _core_names()[0]
    )


_core = None
_CORE_ERROR = None
try:
    _core = _load_core()
except Exception as _e:                               # reported from run(), not at import
    _CORE_ERROR = str(_e)

REQUIRED_CORE_ABI = 3
if _core is not None:
    try:
        _core.mesh_core_abi.argtypes = []
        _core.mesh_core_abi.restype = ctypes.c_int
        _abi = _core.mesh_core_abi()
    except AttributeError:
        _abi = 1
    if _abi < REQUIRED_CORE_ABI:
        _CORE_ERROR = ("The native core is outdated (ABI %d, need %d). "
                       "Rebuild mesh-warp.so / mesh-warp.dll from the new mesh-warp.c."
                       % (_abi, REQUIRED_CORE_ABI))
        _core = None

# Native Coons tessellation (mesh_coons_tessellate) landed in core ABI 3.
# Older cores still work via the pure-Python fallback in coons_tessellate().
_HAS_COONS_C = False
if _core is not None:
    try:
        _dp0 = ctypes.POINTER(ctypes.c_double)
        _core.mesh_coons_tessellate.argtypes = [
            _dp0, _dp0, ctypes.c_int, ctypes.c_int, ctypes.c_int, _dp0]
        _core.mesh_coons_tessellate.restype = None
        _HAS_COONS_C = True
    except AttributeError:
        pass

_HAS_VP_RENDER = False
if _core is not None:
    try:
        _core.mesh_omp_max_threads.argtypes = []
        _core.mesh_omp_max_threads.restype = ctypes.c_int
        _nthreads = _core.mesh_omp_max_threads()
        if _nthreads <= 1:
            print(f"[mesh-warp] OpenMP threads={_nthreads} — "
                  f"build with -fopenmp for multithreading", file=sys.stderr)
    except AttributeError:
        pass

    _dp   = ctypes.POINTER(ctypes.c_double)

    _core.mesh_preview_render.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        _dp, _dp, ctypes.c_int, ctypes.c_int,
        ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
    ]
    _core.mesh_preview_render.restype = None

    if hasattr(_core, "mesh_preview_render_vp"):
        _core.mesh_preview_render_vp.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            _dp, _dp, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        _core.mesh_preview_render_vp.restype = None
        _HAS_VP_RENDER = True

_HAS_VP_RENDER_REFS = False
if _HAS_VP_RENDER:
    if hasattr(_core, "mesh_preview_render_vp_refs"):
        _core.mesh_preview_render_vp_refs.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            _dp, _dp, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        _core.mesh_preview_render_vp_refs.restype = None
        _HAS_VP_RENDER_REFS = True

    _core.mesh_rbf_build.argtypes = [
        _dp, ctypes.c_int, _dp, ctypes.c_int, ctypes.c_double, _dp]
    _core.mesh_rbf_build.restype = None

    _core.mesh_resample_grid.argtypes = [
        _dp, ctypes.c_int, ctypes.c_int, _dp, _dp,
        _dp, ctypes.c_int, ctypes.c_int, _dp, _dp]
    _core.mesh_resample_grid.restype = None

    _core.mesh_smooth_grid.argtypes = [
        _dp, ctypes.c_int, ctypes.c_int, ctypes.c_double, ctypes.c_int, _dp, _dp]
    _core.mesh_smooth_grid.restype = None


def _new_grid(n_verts):
    """Zeroed flat grid [x0, y0, x1, y1, ...] with n_verts vertices."""
    return (ctypes.c_double * (2 * n_verts))()


def _copy_grid(g):
    return type(g).from_buffer_copy(g)


def _grid_from_pairs(pairs):
    flat = []
    for p in pairs:
        flat.append(float(p[0]))
        flat.append(float(p[1]))
    return (ctypes.c_double * len(flat))(*flat)


def _darr(lst):
    """Python sequence of floats -> ctypes double array."""
    return (ctypes.c_double * len(lst))(*[float(v) for v in lst])


# --- split helpers begin (pure Python; unit-tested without GIMP) -----------
MIN_SPLIT_GAP  = 1.0     # min distance (source px) between neighbouring grid lines
MAX_GRID_LINES = 48      # max cols / rows reachable via the spinners or splits


def uniform_axis(extent, n):
    return [float(extent) * i / n for i in range(n + 1)]


def axis_is_uniform(axis, extent, tol=1e-6):
    n = len(axis) - 1
    return all(abs(axis[i] - float(extent) * i / n) <= tol for i in range(n + 1))


def axis_is_symmetric(axis, extent, tol=0.5):
    n = len(axis) - 1
    return all(abs(axis[i] + axis[n - i] - float(extent)) <= tol for i in range(n + 1))


def _distribute_slots(lo, hi, count):
    """``count`` positions evenly spaced between lo and hi (exclusive),
    i.e. lo + span*k/(count+1) for k = 1..count. Endpoints stay put; used
    by the selection Distribute X/Y commands."""
    if count <= 0:
        return []
    span = float(hi) - float(lo)
    return [float(lo) + span * k / (count + 1) for k in range(1, count + 1)]


def axis_insert_pos(axis, pos, min_gap=MIN_SPLIT_GAP):
    """Where would a new line at source coordinate `pos` go?
    Returns (i, t): between axis[i] and axis[i+1] at fraction t, or None when
    pos is outside the axis or closer than min_gap to an existing line."""
    n = len(axis) - 1
    if pos < axis[0] + min_gap or pos > axis[n] - min_gap:
        return None
    i = 0
    while i < n - 1 and pos > axis[i + 1]:
        i += 1
    if pos - axis[i] < min_gap or axis[i + 1] - pos < min_gap:
        return None
    return i, (pos - axis[i]) / (axis[i + 1] - axis[i])


def grid_insert_column(grid, cols, rows, i, t, span=None):
    """Insert a column between columns i and i+1 at fraction t. Edges are
    straight, so the warped surface is unchanged. grid is a flat sequence.

    span=(j0, j1) marks which horizontal lines the split crosses (T-junctions).
    The new vertex is always straight-interpolated, even outside the span: it
    then lies on the original cell edge, so the mesh stays rectangular there,
    orig_grid matches grid exactly, and resampling neither tears nor shears."""
    stride = cols + 1
    out = []
    for r in range(rows + 1):
        for c in range(stride):
            k = (r * stride + c) * 2
            out.append(grid[k]); out.append(grid[k + 1])
            if c == i:
                k2 = k + 2
                out.append(grid[k]     + t * (grid[k2]     - grid[k]))
                out.append(grid[k + 1] + t * (grid[k2 + 1] - grid[k + 1]))
    return out


def grid_insert_row(grid, cols, rows, j, t, span=None):
    """Insert a row between rows j and j+1 at fraction t.

    span=(c0, c1) marks which vertical lines the split crosses (T-junctions).
    The new vertex is always straight-interpolated, even outside the span: it
    then lies on the original cell edge, so the mesh stays rectangular there,
    orig_grid matches grid exactly, and resampling neither tears nor shears."""
    stride = cols + 1
    out = []
    for r in range(rows + 1):
        for c in range(stride):
            k = (r * stride + c) * 2
            out.append(grid[k]); out.append(grid[k + 1])
        if r == j:
            for c in range(stride):
                k  = (r * stride + c) * 2
                k2 = ((r + 1) * stride + c) * 2
                out.append(grid[k]     + t * (grid[k2]     - grid[k]))
                out.append(grid[k + 1] + t * (grid[k2 + 1] - grid[k + 1]))
    return out


def axis_merge_value(axis, i):
    """Merged position of the neighbours surrounding removed line i."""
    return 0.5 * (axis[i - 1] + axis[i + 1])


def grid_delete_column(grid, cols, rows, i):
    """Drop vertex slot i (0-based column index) from every h-line.

    Remaining slots keep their positions, so removing a previously inserted
    split line restores the surface exactly."""
    stride = cols + 1
    out = []
    for r in range(rows + 1):
        for c in range(stride):
            if c == i:
                continue
            k = (r * stride + c) * 2
            out.append(grid[k]); out.append(grid[k + 1])
    return out


def grid_delete_row(grid, cols, rows, j):
    """Drop h-line j (0-based row index); remaining lines keep their positions."""
    stride = cols + 1
    out = []
    for r in range(rows + 1):
        if r == j:
            continue
        for c in range(stride):
            k = (r * stride + c) * 2
            out.append(grid[k]); out.append(grid[k + 1])
    return out


def cell_span_bounds(axis, pos):
    """(j, lo, hi): the cell of ``axis`` containing source coord ``pos``.

    ``lo``/``hi`` are the cell's bounding lines; ``j`` is its index."""
    n = len(axis) - 1
    i = 0
    while i < n - 1 and pos > axis[i + 1]:
        i += 1
    i = max(0, min(n - 1, i))
    return i, axis[i], axis[i + 1]


def find_nearest_split_line(grid, cols, rows, wx, wy, threshold):
    """Nearest interior grid line to source point (wx, wy), within ``threshold``.

    Returns ('x', i) for a vertical slot or ('h', j) for a horizontal h-line,
    or None when nothing is close enough."""
    def polyline_dist(pts):
        best = float('inf')
        prev = None
        for p in pts:
            if prev is not None:
                ax, ay = prev
                bx, by = p
                dx, dy = bx - ax, by - ay
                L2 = dx * dx + dy * dy
                if L2 <= 1e-12:
                    d = math.hypot(wx - ax, wy - ay)
                else:
                    t = ((wx - ax) * dx + (wy - ay) * dy) / L2
                    t = max(0.0, min(1.0, t))
                    d = math.hypot(wx - (ax + t * dx), wy - (ay + t * dy))
                if d < best:
                    best = d
            else:
                d = math.hypot(wx - p[0], wy - p[1])
                if d < best:
                    best = d
            prev = p
        return best

    best = None
    stride = cols + 1
    for i in range(1, cols):
        pts = []
        for r in range(rows + 1):
            k = (r * stride + i) * 2
            pts.append((grid[k], grid[k + 1]))
        d = polyline_dist(pts)
        if d <= threshold and (best is None or d < best[2]):
            best = ('x', i, d)
    for j in range(1, rows):
        pts = []
        for c in range(cols + 1):
            k = (j * stride + c) * 2
            pts.append((grid[k], grid[k + 1]))
        d = polyline_dist(pts)
        if d <= threshold and (best is None or d < best[2]):
            best = ('h', j, d)
    return None if best is None else (best[0], best[1])


def bezier_edge(p0, p1, t0, t1, t):
    """Cubic Bezier edge point at ``t`` in [0, 1] for a mesh-warp handle.

    Control points sit at ``p0 + (p1 - p0)/3 + t0`` and
    ``p1 - (p1 - p0)/3 + t1``, so ``t0 = t1 = (0, 0)`` reproduces the straight
    chord exactly and each ``ti`` is the offset of the tip relative to its
    vertex (tip = vertex + handle)."""
    dx = (p1[0] - p0[0]) / 3.0
    dy = (p1[1] - p0[1]) / 3.0
    c1x = p0[0] + dx + t0[0]
    c1y = p0[1] + dy + t0[1]
    c2x = p1[0] - dx + t1[0]
    c2y = p1[1] - dy + t1[1]
    mt = 1.0 - t
    b0 = mt * mt * mt
    b1 = 3.0 * mt * mt * t
    b2 = 3.0 * mt * t * t
    b3 = t * t * t
    return (b0 * p0[0] + b1 * c1x + b2 * c2x + b3 * p1[0],
            b0 * p0[1] + b1 * c1y + b2 * c2y + b3 * p1[1])


def _constrain_angle(ox, oy, wx, wy):
    """Snap target ``(wx, wy)`` onto one of 8 rays from origin ``(ox, oy)``.

    The snapped point lies on the ray closest in angle to ``0 deg,
    +-45, +-90, 135, 180`` and preserves the radius ``hypot(wx-ox,
    wy-oy)``.  A zero-length vector returns the origin unchanged.
    """
    dx = float(wx) - float(ox)
    dy = float(wy) - float(oy)
    if dx == 0.0 and dy == 0.0:
        return float(ox), float(oy)
    adx = abs(dx)
    ady = abs(dy)
    r = math.hypot(dx, dy)
    sx = -1.0 if dx < 0.0 else 1.0
    sy = -1.0 if dy < 0.0 else 1.0
    # Diagonal ray when the two components are within a factor of 4
    # (otherwise pick the dominant axis ray).
    if adx <= 4.0 * ady and ady <= 4.0 * adx:
        k = r / math.sqrt(2.0)
        return float(ox) + sx * k, float(oy) + sy * k
    if adx >= ady:
        return float(ox) + sx * r, float(oy)
    return float(ox), float(oy) + sy * r


def _mirror_vertex(nv, cols, rows, idx, mode):
    """Index of vertex ``idx`` mirrored across the symmetry axis.

    Mode 1 mirrors left/right (columns), mode 2 mirrors top/bottom
    (rows).  Returns ``None`` for unknown modes or an empty grid.  A
    vertex on the mirror axis maps to itself; callers may compare the
    result with ``idx`` to skip self-mirroring.
    """
    if nv <= 0 or cols < 0 or rows < 1:
        return None
    c = idx % (cols + 1)
    r = idx // (cols + 1)
    if mode == 1:
        return r * (cols + 1) + (cols - c)
    if mode == 2:
        return (rows - r) * (cols + 1) + c
    return None


def _mirror_delta(mode, dx, dy):
    """Mirror an offset/tangent according to a symmetry mode.

    Mode 1 flips ``dx`` (left/right mirror), mode 2 flips ``dy``
    (top/bottom mirror); any other mode is the identity.
    """
    if mode == 1:
        return -float(dx), float(dy)
    if mode == 2:
        return float(dx), -float(dy)
    return float(dx), float(dy)


def _mirror_pin_pos(x, y, width, height, sym_mode):
    """Mirror a pin position; None when symmetry is off."""
    if sym_mode == 1:
        return (width - x, y)
    if sym_mode == 2:
        return (x, height - y)
    return None


def _nudge_vertex(grid, idx, dx, dy):
    """Translate vertex ``idx`` of a flat grid by ``(dx, dy)`` in place."""
    grid[2 * idx] += dx
    grid[2 * idx + 1] += dy


def _nudge_step(shift=False, ctrl=False):
    """Pixel step for arrow-key nudging (Ctrl = fine 0.1, Shift = coarse 10)."""
    if ctrl:
        return 0.1
    return 10.0 if shift else 1.0


# Handle-drag coupling modes (see MeshWarp._drag_handle_to).
HANDLE_MODES = ('symmetric', 'smooth', 'independent')


def _smooth_opposite(hx, hy, ohx, ohy):
    """Opposite handle for smooth mode: keep the old length ``|opp|``,
    flip the direction of the dragged handle ``(hx, hy)``.

    Degenerate cases: if either vector is zero-length the opposite
    handle is left unchanged (no direction to infer)."""
    ld = math.hypot(float(hx), float(hy))
    lo = math.hypot(float(ohx), float(ohy))
    if ld == 0.0 or lo == 0.0:
        return float(ohx), float(ohy)
    return -float(hx) / ld * lo, -float(hy) / ld * lo


def _scale_axis(values, factor, center=None, lock_ends=False):
    """Scale ``values`` by ``factor`` about their midpoint (or ``center``).

    Pure function returning a new list; length is preserved.
    ``lock_ends`` pins the first/last entry to its original value so a
    mesh boundary stays fixed while the interior scales."""
    f = float(factor)
    c = (float(min(values)) + float(max(values))) * 0.5 if center is None \
        else float(center)
    out = [c + (float(v) - c) * f for v in values]
    if lock_ends and len(out) >= 2:
        out[0] = float(values[0])
        out[-1] = float(values[-1])
    return out


# Default per-cell subdivision used when tessellating Coons-patch handles.
HANDLE_SUBDIV = 4


# Direction indices into the per-vertex handle block
# ([Lx, Ly, Rx, Ry, Ux, Uy, Dx, Dy] — 8 floats per vertex).
HANDLE_L, HANDLE_R, HANDLE_U, HANDLE_D = 0, 1, 2, 3


def vertex_handle(handles, i, d):
    """Tangent vector of direction ``d`` for vertex ``i`` (0=Left..3=Down)."""
    b = 8 * i + 2 * d
    return (handles[b], handles[b + 1])


def coons_cell(P00, P10, P01, P11, t_top, t_bot, t_left, t_right, u, v):
    """Point on the Coons patch over a cell at parameters (u, v) in [0, 1]^2.

    Each edge is a cubic Bezier curve; ``t_*`` is the ``(start, end)`` tangent
    pair along that edge's travel direction (top/bot: left to right,
    left/right: top to bottom). The patch interpolates the edges with the
    standard transfinite (bilinear-corrected) blend, so it is exact on every
    edge and reduces to bilinear interpolation when all tangents are zero."""
    top = bezier_edge(P00, P10, t_top[0], t_top[1], u)
    bot = bezier_edge(P01, P11, t_bot[0], t_bot[1], u)
    left = bezier_edge(P00, P01, t_left[0], t_left[1], v)
    right = bezier_edge(P10, P11, t_right[0], t_right[1], v)
    bx = ((1.0 - u) * (1.0 - v) * P00[0] + u * (1.0 - v) * P10[0]
          + (1.0 - u) * v * P01[0] + u * v * P11[0])
    by = ((1.0 - u) * (1.0 - v) * P00[1] + u * (1.0 - v) * P10[1]
          + (1.0 - u) * v * P01[1] + u * v * P11[1])
    return ((1.0 - v) * top[0] + v * bot[0]
            + (1.0 - u) * left[0] + u * right[0] - bx,
            (1.0 - v) * top[1] + v * bot[1]
            + (1.0 - u) * left[1] + u * right[1] - by)


def coons_tessellate(grid, handles, cols, rows, subdiv=4):
    """Tessellate the whole grid with per-cell Coons patches.

    ``grid`` is flat [x0,y0,x1,y1,...]; ``handles`` holds 8 floats per vertex
    ([Lx,Ly,Rx,Ry,Ux,Uy,Dx,Dy], see :func:`vertex_handle`). ``subdiv`` is the
    number of parameter samples per cell edge. Returns the dense grid plus
    its source axes ``(dense_grid, dense_xs, dense_ys)`` — a denser
    rectangular mesh whose lines subdivide each original interval uniformly."""
    dc, dr = cols * subdiv, rows * subdiv
    out = [0.0] * (2 * (dc + 1) * (dr + 1))
    stride = cols + 1
    for gy in range(dr + 1):
        r = min(gy // subdiv, rows - 1)
        v = (gy - r * subdiv) / float(subdiv)
        for gx in range(dc + 1):
            c = min(gx // subdiv, cols - 1)
            u = (gx - c * subdiv) / float(subdiv)
            i00 = r * stride + c
            i01 = i00 + stride
            b00 = 8 * i00
            b10 = 8 * (i00 + 1)
            b01 = 8 * i01
            b11 = 8 * (i01 + 1)
            P00 = (grid[2 * i00], grid[2 * i00 + 1])
            P10 = (grid[2 * (i00 + 1)], grid[2 * (i00 + 1) + 1])
            P01 = (grid[2 * i01], grid[2 * i01 + 1])
            P11 = (grid[2 * (i01 + 1)], grid[2 * (i01 + 1) + 1])
            # Tangent of each edge along its travel direction:
            #   top: Right(v00) -> Left(v10);  bot: Right(v01) -> Left(v11)
            #   left: Down(v00) -> Up(v01);    right: Down(v10) -> Up(v11)
            t_top = ((handles[b00 + 2], handles[b00 + 3]),
                     (handles[b10], handles[b10 + 1]))
            t_bot = ((handles[b01 + 2], handles[b01 + 3]),
                     (handles[b11], handles[b11 + 1]))
            t_left = ((handles[b00 + 6], handles[b00 + 7]),
                      (handles[b01 + 4], handles[b01 + 5]))
            t_right = ((handles[b10 + 6], handles[b10 + 7]),
                       (handles[b11 + 4], handles[b11 + 5]))
            x, y = coons_cell(P00, P10, P01, P11,
                              t_top, t_bot, t_left, t_right, u, v)
            k = 2 * (gy * (dc + 1) + gx)
            out[k] = x
            out[k + 1] = y
    return out


def _dense_source_axes(xs, ys, cols, rows, subdiv):
    """Dense source axes: subdivide each original interval uniformly."""
    dxs = []
    for c in range(cols):
        x0, x1 = float(xs[c]), float(xs[c + 1])
        step = (x1 - x0) / float(subdiv)
        dxs.extend(x0 + step * i for i in range(subdiv))
    dxs.append(float(xs[cols]))
    dys = []
    for r in range(rows):
        y0, y1 = float(ys[r]), float(ys[r + 1])
        step = (y1 - y0) / float(subdiv)
        dys.extend(y0 + step * i for i in range(subdiv))
    dys.append(float(ys[rows]))
    return dxs, dys


def _build_dense_orig(dc, dr, xs, ys):
    """Rectified dense-source grid for the C core (cached per axis key)."""
    orig = [0.0] * (2 * (dc + 1) * (dr + 1))
    for r in range(dr + 1):
        for c in range(dc + 1):
            k = 2 * (r * (dc + 1) + c)
            orig[k] = xs[c]
            orig[k + 1] = ys[r]
    return _darr(orig)


def coons_tessellate_native(grid, handles, cols, rows, subdiv,
                            as_ctypes=False, out_buf=None):
    """C-core-backed Coons tessellation; ``None`` when core ABI < 3.

    Returns the same flat dense grid as :func:`coons_tessellate`, computed
    inside ``mesh_coons_tessellate`` instead of the pure-Python loops.
    ``as_ctypes=True`` returns the raw ctypes array (skipping the list
    conversion done by the caller); the default keeps the old ``list``
    result for compatibility."""
    if not (_HAS_COONS_C and _core is not None) or subdiv <= 1:
        return None
    dc, dr = cols * subdiv, rows * subdiv
    n = 2 * (dc + 1) * (dr + 1)
    if out_buf is not None and len(out_buf) == n:
        out = out_buf                      # reused scratch: no per-frame alloc
    else:
        out = (ctypes.c_double * n)()
    # Accept ctypes arrays directly (zero-copy) or plain sequences.
    g = grid if isinstance(grid, ctypes.Array) else \
        (ctypes.c_double * len(grid))(*grid)
    h = handles if isinstance(handles, ctypes.Array) else \
        (ctypes.c_double * len(handles))(*handles)
    fn = getattr(_core, "mesh_coons_tessellate", None)
    if fn is None:
        return None
    fn(g, h, cols, rows, subdiv, out)
    return out if as_ctypes else list(out)


def mesh_tessellate(grid, handles, xs, ys, cols, rows, subdiv=4):
    """Coons-tessellated mesh plus source axes for the rectangular C core.

    ``handles[i*8:(i+1)*8]`` holds the four tangent offsets of vertex i in
    source space (tip = vertex + handle). ``xs``/``ys`` are the original
    source lines; the returned dense axes subdivide each interval uniformly."""
    if subdiv <= 1:
        return list(grid), list(xs), list(ys)
    dxs, dys = _dense_source_axes(xs, ys, cols, rows, subdiv)
    dense = coons_tessellate_native(grid, handles, cols, rows, subdiv)
    if dense is None:
        dense = coons_tessellate(grid, handles, cols, rows, subdiv)
    return dense, dxs, dys


def inverse_bilinear(q, px, py):
    """q = [(x,y) of d00, d10, d11, d01]. Solve q(u,v) = (px,py); (u,v) or None."""
    (x00, y00), (x10, y10), (x11, y11), (x01, y01) = q
    bx, by = x10 - x00, y10 - y00
    cx, cy = x01 - x00, y01 - y00
    dx, dy = x00 - x10 + x11 - x01, y00 - y10 + y11 - y01
    for u0, v0 in ((0.5, 0.5), (0.1, 0.1), (0.9, 0.1), (0.1, 0.9), (0.9, 0.9)):
        u, v = u0, v0
        ok = False
        for _ in range(24):
            fx = x00 + bx * u + cx * v + dx * u * v - px
            fy = y00 + by * u + cy * v + dy * u * v - py
            if fx * fx + fy * fy < 1e-12:
                ok = True
                break
            jxu, jxv = bx + dx * v, cx + dx * u
            jyu, jyv = by + dy * v, cy + dy * u
            det = jxu * jyv - jxv * jyu
            if abs(det) < 1e-12:
                break
            u -= (fx * jyv - fy * jxv) / det
            v -= (jxu * fy - jyu * fx) / det
        if ok and -1e-6 <= u <= 1 + 1e-6 and -1e-6 <= v <= 1 + 1e-6:
            return min(1.0, max(0.0, u)), min(1.0, max(0.0, v))
    return None


def locate_in_mesh(grid, cols, rows, px, py):
    """Screen-independent hit test: mesh point -> (r, c, u, v) or None."""
    stride = cols + 1
    for r in range(rows):
        for c in range(cols):
            k00 = (r * stride + c) * 2
            k10 = k00 + 2
            k01 = ((r + 1) * stride + c) * 2
            k11 = k01 + 2
            xs4 = (grid[k00], grid[k10], grid[k11], grid[k01])
            ys4 = (grid[k00 + 1], grid[k10 + 1], grid[k11 + 1], grid[k01 + 1])
            if px < min(xs4) - 1e-6 or px > max(xs4) + 1e-6:
                continue
            if py < min(ys4) - 1e-6 or py > max(ys4) + 1e-6:
                continue
            res = inverse_bilinear(list(zip(xs4, ys4)), px, py)
            if res is not None:
                return r, c, res[0], res[1]
    return None
# --- split helpers end -----------------------------------------------------


def _surface_ptr(surf):
    """Address of a Cairo ARGB32 image surface's pixel data (stride must be w*4)."""
    if surf.get_stride() != surf.get_width() * 4:
        raise RuntimeError("unexpected cairo stride")
    surf.flush()
    mv = surf.get_data()
    return ctypes.addressof(ctypes.c_char.from_buffer(mv))


PLUG_IN_PROC   = "plug-in-mesh-warp"
PLUG_IN_BINARY = "mesh_warp"
GEGL_OP_NAME   = "custom:mesh-warp"
GEGL_OP_LABEL  = "Mesh Warp"

PRESETS = [
    "Custom", "Arc", "Arc Lower", "Arc Upper", "Arch",
    "Bulge", "Shell Lower", "Shell Upper", "Flag", "Wave",
    "Fish", "Rise", "FishEye", "Inflate", "Squeeze", "Twist",
]


# ---------------------------------------------------------------------------
# Layer-reference preview helpers
# ---------------------------------------------------------------------------

LAYER_MODE_OFF, LAYER_MODE_NEAREST, LAYER_MODE_COMPOSITE = 0, 1, 2
LAYER_MODE_LABELS = ("Off", "Nearest", "Composite")


def layer_stack_bottom_to_top(image):
    """Layer metadata bottom-to-top: [(index, visible)].

    ``image`` is a Gimp.Image; ``get_layers()`` returns the image children
    front-to-back, so we reverse.  Index here equals stack position where
    0 is the bottom-most layer."""
    layers = list(image.get_layers())
    layers.reverse()                      # front-to-back -> bottom-to-top
    out = []
    for i, l in enumerate(layers):
        try:
            vis = bool(l.get_visible())
        except Exception:
            vis = True
        out.append((i, vis))
    return out


def select_side_layers(entries, sel_index, side, mode):
    """Pick reference layers on one side of the selected layer.

    ``entries`` is the bottom-to-top [(index, visible)] list from
    :func:`layer_stack_bottom_to_top`; ``side`` +1 = above, -1 = below;
    ``mode`` is one of LAYER_MODE_*.  Returns the chosen entries in draw
    order (bottom-most first)."""
    if mode == LAYER_MODE_OFF or not entries:
        return []
    others = sorted((e for e in entries if e[0] != sel_index))
    if side > 0:
        cand = [e for e in others if e[0] > sel_index]
    else:
        cand = [e for e in reversed(others) if e[0] < sel_index]
    vis = [e for e in cand if e[1]]
    if not vis:
        return []
    if mode == LAYER_MODE_NEAREST:
        # closest visible layer to the selection
        return [vis[0]] if side > 0 else [max(vis)]
    return sorted(vis)                     # composite, bottom-most first


def ref_layer_geometry(dx, dy, w, h, cw, ch):
    """Overlap of a layer rect with the canvas; None if no overlap."""
    x0, y0 = max(dx, 0), max(dy, 0)
    x1, y1 = min(dx + w, cw), min(dy + h, ch)
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


# ---------------------------------------------------------------------------
# Pin & preset math
# ---------------------------------------------------------------------------

class Pin:
    __slots__ = ('sx', 'sy', 'dx', 'dy')

    def __init__(self, sx, sy):
        self.sx = float(sx); self.sy = float(sy)
        self.dx = float(sx); self.dy = float(sy)

    def to_list(self):
        return [self.sx, self.sy, self.dx, self.dy]

    @classmethod
    def from_list(cls, lst):
        p = cls(lst[0], lst[1])
        p.dx = float(lst[2]); p.dy = float(lst[3])
        return p


def evaluate_warp_preset(preset_name, u, v, bend=0.5,
                         h_dist=0.0, v_dist=0.0, is_vertical=False):
    if preset_name == "Custom" or (abs(bend) < 1e-5 and abs(h_dist) < 1e-5
                                   and abs(v_dist) < 1e-5):
        return u, v
    if is_vertical:
        u, v = v, u
    xc = 2.0 * u - 1.0
    yc = 2.0 * v - 1.0
    if abs(h_dist) > 1e-5:
        yc = yc * max(0.05, 1.0 - h_dist * xc * 0.5)
    if abs(v_dist) > 1e-5:
        xc = xc * max(0.05, 1.0 - v_dist * yc * 0.5)
    u_base = (xc + 1.0) * 0.5
    v_base = (yc + 1.0) * 0.5
    b = bend
    if preset_name == "Arc":
        curve = 1.0 - xc * xc
        v_out = v_base - b * 0.5 * curve; u_out = u_base
    elif preset_name == "Arc Lower":
        curve = 1.0 - xc * xc
        v_out = v_base + b * 0.5 * v_base * curve; u_out = u_base
    elif preset_name == "Arc Upper":
        curve = 1.0 - xc * xc
        v_out = v_base - b * 0.5 * (1.0 - v_base) * curve; u_out = u_base
    elif preset_name == "Arch":
        curve = 1.0 - xc * xc
        v_out = v_base - b * 0.45 * curve; u_out = u_base
    elif preset_name == "Bulge":
        cx = 1.0 - xc * xc; cy = 1.0 - yc * yc
        v_out = 0.5 + yc * 0.5 * (1.0 + b * 0.4 * cx)
        u_out = 0.5 + xc * 0.5 * (1.0 + b * 0.25 * cy)
    elif preset_name == "Shell Lower":
        curve = 1.0 - xc * xc
        u_out = 0.5 + xc * 0.5 * (1.0 + b * 0.5 * v_base)
        v_out = v_base + b * 0.35 * v_base * curve
    elif preset_name == "Shell Upper":
        curve = 1.0 - xc * xc
        u_out = 0.5 + xc * 0.5 * (1.0 + b * 0.5 * (1.0 - v_base))
        v_out = v_base - b * 0.35 * (1.0 - v_base) * curve
    elif preset_name == "Flag":
        wave = math.sin(u_base * 2.0 * math.pi)
        v_out = v_base - b * 0.25 * wave; u_out = u_base
    elif preset_name == "Wave":
        wave = math.sin(u_base * 2.0 * math.pi)
        v_out = v_base - b * 0.3 * wave * (0.8 + 0.4 * yc)
        u_out = u_base + b * 0.05 * math.cos(u_base * 2.0 * math.pi)
    elif preset_name == "Fish":
        sy_ = (1.0 - u_base * 0.65) * 0.7 + 0.3 + b * 0.4 * math.sin(u_base * math.pi)
        v_out = 0.5 + yc * 0.5 * sy_
        u_out = u_base - b * 0.1 * math.sin(u_base * math.pi)
    elif preset_name == "Rise":
        v_out = v_base - b * 0.45 * (u_base - 0.5) - b * 0.15 * math.sin(u_base * math.pi)
        u_out = u_base
    elif preset_name == "FishEye":
        r = math.hypot(xc, yc)
        if r > 1e-6:
            rw = r * (1.0 + b * 0.5 * (1.0 - min(1.0, r)))
            ratio = rw / r
            u_out = 0.5 + 0.5 * xc * ratio
            v_out = 0.5 + 0.5 * yc * ratio
        else:
            u_out = v_out = 0.5
    elif preset_name == "Inflate":
        factor = (1.0 - xc * xc) * (1.0 - yc * yc)
        u_out = 0.5 + xc * 0.5 * (1.0 + b * 0.4 * factor)
        v_out = 0.5 + yc * 0.5 * (1.0 + b * 0.4 * factor)
    elif preset_name == "Squeeze":
        cx = 1.0 - xc * xc; cy = 1.0 - yc * yc
        v_out = 0.5 + yc * 0.5 * (1.0 - b * 0.45 * cx)
        u_out = 0.5 + xc * 0.5 * (1.0 - b * 0.2 * cy)
    elif preset_name == "Twist":
        r = math.hypot(xc, yc)
        theta = math.atan2(yc, xc) + b * math.pi * 0.75 * (1.0 - min(1.0, r))
        u_out = 0.5 + 0.5 * r * math.cos(theta)
        v_out = 0.5 + 0.5 * r * math.sin(theta)
    else:
        u_out, v_out = u_base, v_base
    if is_vertical:
        u_out, v_out = v_out, u_out
    return u_out, v_out


# ---------------------------------------------------------------------------
# User presets (normalized JSON)
# ---------------------------------------------------------------------------

PRESET_VERSION = 1


def user_preset_dir():
    try:
        base = str(GLib.get_user_data_dir())
    except Exception:
        base = os.path.expanduser("~/.local/share")
    return os.path.join(base, "mesh-warp", "presets")


def _norm_axis(vals, span):
    if not vals or span <= 0:
        return None
    return [float(v) / float(span) for v in vals]


def normalize_preset(state, width, height):
    """Capture-state (pixel coords) -> resolution-independent preset dict."""
    w = float(width)
    h = float(height)
    return {
        'version': PRESET_VERSION,
        'cols': int(state['cols']),
        'rows': int(state['rows']),
        'mode': state.get('mode', 'grid'),
        'xs_norm': _norm_axis(state.get('xs'), w),
        'ys_norm': _norm_axis(state.get('ys'), h),
        'grid': [[float(p[0]) / w, float(p[1]) / h]
                 for p in (state.get('grid') or [])],
        'handles': [float(v) for v in (state.get('handles') or [])],
        'pins': [[p[0] / w, p[1] / h, p[2] / w, p[3] / h]
                 for p in (state.get('pins') or [])],
    }


def denormalize_preset(data, width, height):
    """Preset dict -> capture-state dict at (width, height), or None if bad."""
    if not isinstance(data, dict) or data.get('version', 1) > PRESET_VERSION:
        return None
    try:
        cols = int(data['cols'])
        rows = int(data['rows'])
        grid = data['grid']
        n = (cols + 1) * (rows + 1)
        if len(grid) != n:
            return None
        xs = data.get('xs_norm')
        ys = data.get('ys_norm')
        if xs is not None and len(xs) != cols + 1:
            xs = None
        if ys is not None and len(ys) != rows + 1:
            ys = None
        w, h = float(width), float(height)
        nv = 8 * n
        handles = [float(v) for v in (data.get('handles') or [])]
        if len(handles) < nv:
            handles += [0.0] * (nv - len(handles))
        return {
            'cols': cols,
            'rows': rows,
            'mode': data.get('mode', 'grid'),
            'xs': [v * w for v in xs] if xs else uniform_axis(w, cols),
            'ys': [v * h for v in ys] if ys else uniform_axis(h, rows),
            'grid': [[p[0] * w, p[1] * h] for p in grid],
            'handles': handles[:nv],
            'pins': [[p[0] * w, p[1] * h, p[2] * w, p[3] * h]
                     for p in (data.get('pins') or [])],
        }
    except (KeyError, TypeError, ValueError):
        return None


def save_user_preset(path, state, width, height):
    """Write normalized preset JSON; True on success, False on I/O error."""
    try:
        data = normalize_preset(state, width, height)
        with open(path, 'w') as f:
            json.dump(data, f)
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def load_user_preset(path, width, height):
    """Read preset JSON scaled to (width, height); dict or None if bad."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return denormalize_preset(data, width, height)


# ---------------------------------------------------------------------------
# Filter-dialog watcher support (see the watcher block in mesh-warp.c)
# ---------------------------------------------------------------------------

def _mwlog(msg):
    """Timestamped debug line (MW_DEBUG); stamps match the C side's [t=]."""
    if os.environ.get("MW_DEBUG"):
        print(f"[t={int(time.time() * 1000) % 1000000}] [mw-py] {msg}", flush=True)


def _find_mw_filter(drawable):
    """The Mesh Warp DrawableFilter on ``drawable``, or None."""
    try:
        filters = drawable.get_filters()
    except Exception:
        return None
    for filt in filters or []:
        try:
            if filt.get_operation_name() == GEGL_OP_NAME:
                return filt
        except Exception:
            continue
    return None


# The watcher already asked GIMP for the target layer's filters; the editor
# reuses the result (valid a few seconds, same drawable) instead of a second
# round trip through a busy GIMP.
_FILTER_CACHE = {"id": None, "filt": None, "t": 0.0}


def _filter_cache_put(drawable, filt):
    try:
        _FILTER_CACHE["id"] = drawable.get_id()
        _FILTER_CACHE["filt"] = filt
        _FILTER_CACHE["t"] = time.monotonic()
    except Exception:
        _FILTER_CACHE["id"] = None


def _filter_cache_take(drawable):
    """Return (True, filter) if a fresh entry exists for this drawable."""
    try:
        ok = (_FILTER_CACHE["id"] is not None
              and _FILTER_CACHE["id"] == drawable.get_id()
              and time.monotonic() - _FILTER_CACHE["t"] < 5.0)
        filt = _FILTER_CACHE["filt"]
    except Exception:
        ok, filt = False, None
    _FILTER_CACHE["id"] = None
    _FILTER_CACHE["filt"] = None
    return (True, filt) if ok else (False, None)


WATCH_PROC    = "plug-in-mesh-warp-watcher"
WATCH_TRIGGER = os.path.join(GLib.get_tmp_dir(), "mesh-warp-trigger")
WATCH_ACK     = os.path.join(GLib.get_tmp_dir(), "mesh-warp-ack")
WATCH_CLAIM   = os.path.join(GLib.get_tmp_dir(), "mesh-warp-claim")
_WATCH_PENDING = [False]


def _watch_enabled():
    """On by default; MW_WATCH=0 disables it."""
    return os.environ.get("MW_WATCH", "1") != "0"


def _watch_claim():
    """Tell the C side we took the trigger and are building the editor, so
    it waits much longer than its short default (huge layers are slow)."""
    try:
        with open(WATCH_CLAIM, "w") as fh:
            fh.write("1")
    except Exception:
        pass
    _mwlog("watcher: claimed")


def _watch_ack():
    """Tell the C side the editor is up so it can cancel the hidden GEGL
    dialog (which triggers GIMP's expensive re-render) now, not before."""
    if not _WATCH_PENDING[0]:
        return
    _WATCH_PENDING[0] = False
    try:
        with open(WATCH_ACK, "w") as fh:
            fh.write("1")
    except Exception:
        pass
    _mwlog("watcher: ack")


def _walk_layers(layers):
    for l in layers:
        yield l
        try:
            if l.is_group():
                yield from _walk_layers(l.get_children())
        except Exception:
            pass


def _read_watch_hint():
    """Title of the GIMP image window the clicked filter belongs to (written
    by the C hook after the first line of the trigger file), or ""."""
    try:
        with open(WATCH_TRIGGER, "r", encoding="utf-8", errors="replace") as fh:
            parts = fh.read().split("\n", 1)
        return parts[1].strip() if len(parts) > 1 else ""
    except Exception:
        return ""


def _editing_layer(img):
    """Layer whose filter GIMP's own tool is editing right now.

    The tool adds a fresh preview filter (highest id) to that layer, so the
    layer owning the newest filter of this op, with 2+ of them, is the one
    whose fx entry was clicked - even if it is not the selected layer."""
    best = None            # (filter id, layer, count on that layer)
    for l in _walk_layers(list(img.get_layers() or [])):
        ids = []
        for f in list(l.get_filters() or []):
            try:
                if f.get_operation_name() != GEGL_OP_NAME:
                    continue
                ids.append(int(f.get_property("id")))
            except Exception:
                continue
        if ids and (best is None or max(ids) > best[0]):
            best = (max(ids), l, len(ids))
    if best is not None and best[2] >= 2:
        return best[1]
    return None


def _find_watch_target(hint=""):
    """Pick (image, drawable): a selected layer that already has the filter,
    else any layer with it, else the first image's selected layer."""
    try:
        images = list(Gimp.get_images() or [])
    except Exception:
        images = []

    fallback = None
    any_with_filter = None

    # The image window title looks like "*[name]-<id>.<n> (...) WxH - GIMP":
    # scan the image whose fx entry was clicked first, and prefer it.
    _matched = False
    if hint:
        try:
            _m = [i for i in images
                  if ("%s-%d." % (i.get_name(), i.get_id())) in hint]
            if _m:
                images = _m + [i for i in images if i not in _m]
                _matched = True
        except Exception:
            pass
    _mwlog(f"target: image matched={_matched}")

    if _matched:
        try:
            _el = _editing_layer(images[0])
        except Exception:
            _el = None
        if _el is not None:
            _mwlog(f"target: editing layer id={_el.get_id()} (preview filter)")
            _filter_cache_put(_el, _find_mw_filter(_el))
            return images[0], _el

    for _i, img in enumerate(images):
        try:
            sel = list(img.get_selected_drawables() or [])
        except Exception:
            sel = []

        for d in sel:
            f = _find_mw_filter(d)
            if f is not None:
                _filter_cache_put(d, f)
                return img, d

        if (fallback is None and len(sel) == 1
                and isinstance(sel[0], Gimp.Layer)):
            fallback = (img, sel[0])

        if any_with_filter is None:
            try:
                for l in _walk_layers(list(img.get_layers() or [])):
                    f = _find_mw_filter(l)
                    if f is not None:
                        _filter_cache_put(l, f)
                        any_with_filter = (img, l)
                        break
            except Exception:
                pass

        if _matched and _i == 0 and any_with_filter:
            return any_with_filter

    return any_with_filter or fallback


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------

class MeshWarpDialog(Gtk.Dialog):
    MODE_GRID   = 0
    MODE_PUPPET = 1
    MAX_PREVIEW_DIM = 2048

    def __init__(self, image, drawable):
        super().__init__(
            title="Interactive Mesh Warp & Presets",
            modal=True, destroy_with_parent=True)
        self.set_default_size(1100, 820)
        self.set_position(Gtk.WindowPosition.CENTER)

        self._dead = False
        self._max_state = False
        self._opacity = 1.0
        self._updating_ui = False
        self._mesh_seq = 0
        self._mesh_path_cache = None
        self._undo_stack = []
        self._redo_stack = []

        self._drag_pushed = False
        self._drag_active = None
        self._drag_timer = None
        self._pending_drag_xy = None
        self._last_drag_t = 0.0
        self._tick_ms = 16.0
        self._preset_timer = None

        self.image = image
        self.drawable = drawable

        # ---- layer reference preview (read-only background) ----
        self._layer_above_mode = LAYER_MODE_OFF
        self._layer_below_mode = LAYER_MODE_OFF
        self._layer_info = []      # bottom-to-top [{'layer','dx','dy','w','h','visible'}]
        self._layer_pixels = {}    # index -> (cairo surface|None, bytearray data)
        self._ref_cache = {}       # side -> (mode, cairo surface|None)
        self._composed_key = None
        self._composed_surface = None
        self._build_layer_stack()
        _mwlog("init: layer stack built")

        self.existing_mesh_warp_filter = self.find_existing_mesh_warp_filter()
        loaded_state = None
        if self.existing_mesh_warp_filter is not None:
            loaded_state = self.try_load_filter_state(self.existing_mesh_warp_filter)
            if loaded_state is None:
                self.existing_mesh_warp_filter = None

        _mwlog("init: filter state loaded")
        canvas_w = drawable.get_width()
        canvas_h = drawable.get_height()

        if loaded_state is not None:
            self.orig_width  = loaded_state['orig_width']
            self.orig_height = loaded_state['orig_height']
            self.pad_left    = loaded_state['pad_left']
            self.pad_top     = loaded_state['pad_top']
        else:
            self.orig_width  = canvas_w
            self.orig_height = canvas_h
            self.pad_left    = 0
            self.pad_top     = 0

        self.width  = self.orig_width
        self.height = self.orig_height
        self.canvas_w = canvas_w
        self.canvas_h = canvas_h

        # ---- source snapshot ----
        rect = Gegl.Rectangle.new(0, 0, canvas_w, canvas_h)
        buf = drawable.get_buffer()
        # The warp preview never needs more than MAX_PREVIEW_DIM px, so for
        # big layers read a downscaled copy straight from GEGL (mipmaps):
        # ~16x less data, which matters a lot when GIMP is busy rendering
        # its own filter preview at the same time (fx re-edit path).
        self._lowres_surface = None
        self.raw_src_pixels = None
        cap = MeshWarpDialog.MAX_PREVIEW_DIM
        if ((canvas_w > cap or canvas_h > cap)
                and os.environ.get("MW_FULLREAD") != "1"):
            self._lowres_surface = self._read_lowres(buf, canvas_w, canvas_h, cap)
        if self._lowres_surface is None:
            self.raw_src_pixels = bytes(
                buf.get(rect, 1.0, "cairo-ARGB32", Gegl.AbyssPolicy.NONE))
        _mwlog(f"init: pixels read ({canvas_w}x{canvas_h}"
               + (", lowres)" if self._lowres_surface is not None else ")"))
        self._full_src_surface = None
        self._preview_surface  = None
        self._preview_key      = None
        self._preview_sx_scale = 1.0
        self._preview_sy_scale = 1.0
        self._preview_ptr      = None

        self._checker_surf = None
        self._checker_pattern = self._make_checker_pattern()

        # ---- warp output surface ----
        self._dst_ptr     = None
        self._dst_surface = None
        self._dst_w       = 0
        self._dst_h       = 0

        # ---- mesh (flat ctypes double arrays) ----
        self.cols = loaded_state['cols'] if loaded_state else 4
        self.rows = loaded_state['rows'] if loaded_state else 4
        if loaded_state is not None and loaded_state.get('xs') and loaded_state.get('ys'):
            self.xs = list(loaded_state['xs'])
            self.ys = list(loaded_state['ys'])
        else:
            self.xs = uniform_axis(self.width, self.cols)
            self.ys = uniform_axis(self.height, self.rows)
        self.orig_grid = None
        self.grid = None
        self.init_mesh()
        # Bezier handles: 4 tangent offsets per vertex
        # ([Lx,Ly,Rx,Ry,Ux,Uy,Dx,Dy]; tip = vertex + handle).
        self.handles = [0.0] * (8 * self._nv())
        self._handles_seq = 0
        self._eff_mesh_cache = None
        if loaded_state is not None:
            self.grid = _grid_from_pairs(loaded_state['grid'])

        # ---- puppet pins ----
        self.mode = loaded_state.get('mode', self.MODE_GRID) if loaded_state else self.MODE_GRID
        self.pins = []
        if loaded_state is not None and 'pins' in loaded_state:
            self.pins = [Pin.from_list(l) for l in loaded_state['pins']]
        self.puppet_radius = 150.0
        self.active_pin_index = None
        self.hovered_pin_index = None

        # ---- preset state ----
        self.current_preset = "Custom"
        self.bend_val = 0.5
        self.h_dist_val = 0.0
        self.v_dist_val = 0.0
        self.is_vertical_preset = False
        self.updating_ui_preset = False

        # ---- viewport ----
        self.pan_x = 25.0; self.pan_y = 25.0
        self.zoom = 1.0
        self.pan_start_x = 0.0; self.pan_start_y = 0.0
        self.is_panning = False
        self.space_pressed = False

        # ---- selection / drag ----
        self.selected_indices = set()
        self.active_index = None
        self.hovered_index = None
        self.is_dragging_points = False
        self.is_dragging_pins = False
        self.is_dragging_handles = False
        self.active_handle_dir = None
        self._drag_ctrl = False       # Shift held while pressing -> constrained drag
        self.drag_mouse_start = (0.0, 0.0)
        self.drag_start_grid = None

        self.is_box_selecting = False
        self.box_start = (0.0, 0.0)
        self.box_current = (0.0, 0.0)

        # ---- split warp ----
        self.split_mode = None          # None | 'v' | 'h' | 'x'
        self.split_hover = None         # (x_src, y_src) under the pointer
        self.split_shift = False        # Shift held -> partial (T-junction) line
        self.linked_handles = True      # Split Handles toggle off -> linked L<->R, U<->D
        self.handle_mode = 'symmetric'  # symmetric | smooth | independent (E4)
        self._handle_shift = False      # Shift held while grabbing a handle -> temp split
        self.split_ctrl = False         # Ctrl held -> delete nearest line
        self._split_ui_lock = False

        # ---- options ----
        self.lock_boundary = False
        self.use_falloff = False
        self.falloff_radius = 120.0
        self.expand_layer = True
        self.symmetry_mode = 0
        self.show_grid = True
        self.show_ghost = False
        self.show_checker = True

        self._diag = os.environ.get('MESH_WARP_DIAG') == '1'
        self.MAX_PREVIEW_DIM = 2048

        self.build_ui()
        self.connect("key-press-event", self._on_dialog_key)
        self.connect("destroy", self._on_destroy)
        self.fit_to_view()

    def _on_destroy(self, widget):
        self._dead = True
        for attr in ("_drag_timer", "_preset_timer"):
            tid = getattr(self, attr, None)
            if tid is not None:
                try:
                    GLib.source_remove(tid)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._mesh_path_cache = None
        self._preview_surface = None
        self._full_src_surface = None
        self._lowres_surface = None
        self._dst_surface = None

    # ==================================================================
    # Grid init & Undo/Redo
    # ==================================================================

    def _nv(self):
        return (self.cols + 1) * (self.rows + 1)

    def rebuild_orig_mesh(self):
        cols, rows = self.cols, self.rows
        g = _new_grid((cols + 1) * (rows + 1))
        k = 0
        for r in range(rows + 1):
            y = float(self.ys[r])
            for c in range(cols + 1):
                g[k] = float(self.xs[c])
                g[k + 1] = y
                k += 2
        self.orig_grid = g

    def _reset_vertex(self, i):
        self.grid[2 * i] = self.orig_grid[2 * i]
        self.grid[2 * i + 1] = self.orig_grid[2 * i + 1]

    def init_mesh(self):
        self.rebuild_orig_mesh()
        self.grid = _copy_grid(self.orig_grid)
        self._mesh_seq = getattr(self, "_mesh_seq", 0) + 1

    def _capture_state(self):
        return {
            'cols': int(self.cols),
            'rows': int(self.rows),
            'mode': int(self.mode),
            'xs': list(self.xs),
            'ys': list(self.ys),
            'grid': _copy_grid(self.grid),
            'pins': [p.to_list() for p in self.pins],
            'handles': list(getattr(self, 'handles', None) or []),
        }

    def _update_history_buttons(self):
        undo_btn = getattr(self, 'undo_btn', None)
        if undo_btn is not None:
            undo_btn.set_sensitive(bool(self._undo_stack))
        redo_btn = getattr(self, 'redo_btn', None)
        if redo_btn is not None:
            redo_btn.set_sensitive(bool(self._redo_stack))

    def _push_undo(self):
        self._undo_stack.append(self._capture_state())
        if len(self._undo_stack) > 64:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._update_history_buttons()

    def _apply_undo_state(self, st):
        self._updating_ui = True
        try:
            self.cols = st['cols']
            self.rows = st['rows']
            self.mode = st['mode']
            self.xs = list(st.get('xs') or uniform_axis(self.width, self.cols))
            self.ys = list(st.get('ys') or uniform_axis(self.height, self.rows))
            self.rebuild_orig_mesh()
            self.grid = _copy_grid(st['grid'])
            self.pins = [Pin.from_list(p) for p in st['pins']]
            h = list(st.get('handles') or [])
            n = 8 * self._nv()
            if len(h) != n:
                h = (h + [0.0] * n)[:n]
            self.handles = h
            self._handles_seq += 1
            self.selected_indices.clear()
            self.active_index = None
            self.active_pin_index = None
            self.cols_spin.set_value(self.cols)
            self.rows_spin.set_value(self.rows)
            if self.mode == self.MODE_PUPPET:
                self.mode_puppet_btn.set_active(True)
            else:
                self.mode_grid_btn.set_active(True)
            self._update_mode_ui()
            self._mesh_seq += 1
            self.drawing_area.queue_draw()
        finally:
            self._updating_ui = False

    def _do_undo(self):
        if not self._undo_stack:
            self._update_history_buttons()
            return False
        self._redo_stack.append(self._capture_state())
        self._apply_undo_state(self._undo_stack.pop())
        self._update_history_buttons()
        return True

    def _do_redo(self):
        if not self._redo_stack:
            self._update_history_buttons()
            return False
        self._undo_stack.append(self._capture_state())
        self._apply_undo_state(self._redo_stack.pop())
        self._update_history_buttons()
        return True

    # ==================================================================
    # Filter round-trip
    # ==================================================================

    def find_existing_mesh_warp_filter(self):
        hit, filt = _filter_cache_take(self.drawable)
        if hit and filt is not None:
            return filt
        return _find_mw_filter(self.drawable)

    def try_load_filter_state(self, filt):
        try:
            econfig = filt.get_config()
            loaded_cols = int(econfig.get_property("cols"))
            loaded_rows = int(econfig.get_property("rows"))
            loaded_json = econfig.get_property("grid-json")

            try:
                pad_left    = int(econfig.get_property("pad-left"))
                pad_top     = int(econfig.get_property("pad-top"))
                orig_width  = int(econfig.get_property("orig-width"))
                orig_height = int(econfig.get_property("orig-height"))
            except Exception:
                pad_left = pad_top = 0
                orig_width = self.drawable.get_width()
                orig_height = self.drawable.get_height()

            try:
                loaded_pins_json = econfig.get_property("pins-json") or ""
                loaded_mode      = econfig.get_property("mode") or "grid"
            except Exception:
                loaded_pins_json = ""
                loaded_mode = "grid"

            padded_grid = [list(p) for p in json.loads(loaded_json)]
            expected_n = (loaded_cols + 1) * (loaded_rows + 1)
            if len(padded_grid) != expected_n:
                Gimp.message("Mesh Warp: grid size mismatch, starting fresh.")
                return None

            grid = [[x - pad_left, y - pad_top] for x, y in padded_grid]

            xs = ys = None
            try:
                xs = [float(v) for v in json.loads(econfig.get_property("xs-json") or "[]")]
                ys = [float(v) for v in json.loads(econfig.get_property("ys-json") or "[]")]
            except Exception:
                xs = ys = None
            if (not xs or not ys or len(xs) != loaded_cols + 1
                    or len(ys) != loaded_rows + 1):
                xs = ys = None          # legacy filter: evenly spaced

            pins = []
            if loaded_pins_json:
                try:
                    raw = json.loads(loaded_pins_json)
                    pins = [list(p) for p in raw]
                except Exception:
                    pins = []

            mode = self.MODE_PUPPET if loaded_mode == "puppet" else self.MODE_GRID
            return {
                'cols': loaded_cols, 'rows': loaded_rows, 'grid': grid,
                'pad_left': pad_left, 'pad_top': pad_top,
                'orig_width': orig_width, 'orig_height': orig_height,
                'pins': pins, 'mode': mode,
                'xs': xs, 'ys': ys,
            }
        except Exception as e:
            Gimp.message(f"Mesh Warp: could not restore state ({e})")
            return None

    # ==================================================================
    # UI construction
    # ==================================================================

    def build_ui(self):
        content_area = self.get_content_area()
        content_area.set_spacing(6)
        content_area.set_border_width(8)

        preset_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        preset_bar.pack_start(Gtk.Label(label="<b>Mode:</b>", use_markup=True), False, False, 0)

        self.mode_grid_btn = Gtk.RadioButton.new_with_label(None, "Grid")
        self.mode_puppet_btn = Gtk.RadioButton.new_with_label_from_widget(
            self.mode_grid_btn, "Puppet")
        self.mode_grid_btn.set_active(self.mode == self.MODE_GRID)
        self.mode_puppet_btn.set_active(self.mode == self.MODE_PUPPET)
        self.mode_grid_btn.connect("toggled", self.on_mode_toggled)
        self.mode_puppet_btn.connect("toggled", self.on_mode_toggled)
        preset_bar.pack_start(self.mode_grid_btn, False, False, 0)
        preset_bar.pack_start(self.mode_puppet_btn, False, False, 0)
        preset_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)

        preset_bar.pack_start(Gtk.Label(label="<b>Preset:</b>", use_markup=True), False, False, 0)
        self.preset_combo = Gtk.ComboBoxText()
        for p in PRESETS:
            self.preset_combo.append_text(p)
        self.preset_combo.set_active(0)
        self.preset_combo.connect("changed", self.on_preset_changed)
        preset_bar.pack_start(self.preset_combo, False, False, 0)

        save_mesh_btn = Gtk.Button.new_with_label("Save…")
        save_mesh_btn.set_tooltip_text("Save the current mesh (grid, handles, pins) as a JSON preset")
        save_mesh_btn.connect("clicked", self.on_save_mesh_clicked)
        preset_bar.pack_start(save_mesh_btn, False, False, 0)
        load_mesh_btn = Gtk.Button.new_with_label("Load…")
        load_mesh_btn.set_tooltip_text("Load a mesh preset from a JSON file (Undo restores the previous mesh)")
        load_mesh_btn.connect("clicked", self.on_load_mesh_clicked)
        preset_bar.pack_start(load_mesh_btn, False, False, 0)

        self.orient_toggle = Gtk.ToggleButton(label="Vertical")
        self.orient_toggle.connect("toggled", self.on_orient_toggled)
        preset_bar.pack_start(self.orient_toggle, False, False, 0)
        preset_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)

        preset_bar.pack_start(Gtk.Label(label="Bend:"), False, False, 0)
        self.bend_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, -100, 100, 1)
        self.bend_scale.set_value(50); self.bend_scale.set_size_request(100, -1)
        self.bend_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.bend_scale.connect("value-changed", self.on_preset_param_changed)
        preset_bar.pack_start(self.bend_scale, False, False, 0)

        preset_bar.pack_start(Gtk.Label(label="H-D:"), False, False, 0)
        self.h_dist_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, -100, 100, 1)
        self.h_dist_scale.set_size_request(85, -1)
        self.h_dist_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.h_dist_scale.connect("value-changed", self.on_preset_param_changed)
        preset_bar.pack_start(self.h_dist_scale, False, False, 0)

        preset_bar.pack_start(Gtk.Label(label="V-D:"), False, False, 0)
        self.v_dist_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, -100, 100, 1)
        self.v_dist_scale.set_size_request(85, -1)
        self.v_dist_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.v_dist_scale.connect("value-changed", self.on_preset_param_changed)
        preset_bar.pack_start(self.v_dist_scale, False, False, 0)

        content_area.pack_start(preset_bar, False, False, 0)

        # Row 1: warp/pin parameters (grouped by function).
        param_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        param_bar.pack_start(Gtk.Label(label="Cols:"), False, False, 0)
        self.cols_spin = Gtk.SpinButton.new_with_range(2, MAX_GRID_LINES, 1)
        self.cols_spin.set_value(self.cols)
        self.cols_spin.connect("value-changed", self.on_cols_changed)
        param_bar.pack_start(self.cols_spin, False, False, 0)

        param_bar.pack_start(Gtk.Label(label="Rows:"), False, False, 0)
        self.rows_spin = Gtk.SpinButton.new_with_range(2, MAX_GRID_LINES, 1)
        self.rows_spin.set_value(self.rows)
        self.rows_spin.connect("value-changed", self.on_rows_changed)
        param_bar.pack_start(self.rows_spin, False, False, 0)
        param_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)

        self.puppet_label = Gtk.Label(label="Pin Radius:")
        param_bar.pack_start(self.puppet_label, False, False, 0)
        self.puppet_radius_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 20, 600, 5)
        self.puppet_radius_scale.set_value(self.puppet_radius)
        self.puppet_radius_scale.set_size_request(140, -1)
        self.puppet_radius_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.puppet_radius_scale.connect("value-changed", self.on_puppet_radius_changed)
        param_bar.pack_start(self.puppet_radius_scale, False, False, 0)
        param_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)

        self.falloff_check = Gtk.CheckButton(label="Falloff")
        self.falloff_check.connect("toggled", self.on_falloff_toggled)
        param_bar.pack_start(self.falloff_check, False, False, 0)

        param_bar.pack_start(Gtk.Label(label="Rad:"), False, False, 0)
        self.radius_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 20, 600, 10)
        self.radius_scale.set_value(self.falloff_radius)
        self.radius_scale.set_size_request(85, -1)
        self.radius_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.radius_scale.connect("value-changed", self.on_radius_changed)
        param_bar.pack_start(self.radius_scale, False, False, 0)
        param_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)

        param_bar.pack_start(Gtk.Label(label="Sym:"), False, False, 0)
        self.sym_combo = Gtk.ComboBoxText()
        for t in ("None", "Horizontal (L/R)", "Vertical (T/B)"):
            self.sym_combo.append_text(t)
        self.sym_combo.set_active(0)
        self.sym_combo.connect("changed", self.on_symmetry_changed)
        param_bar.pack_start(self.sym_combo, False, False, 0)

        self.lock_check = Gtk.CheckButton(label="Lock Edges")
        self.lock_check.connect("toggled", self.on_lock_boundary_toggled)
        param_bar.pack_start(self.lock_check, False, False, 0)

        self.expand_check = Gtk.CheckButton(label="Auto-Expand")
        self.expand_check.set_active(True)
        self.expand_check.connect("toggled",
            lambda b: setattr(self, 'expand_layer', b.get_active()))
        param_bar.pack_start(self.expand_check, False, False, 0)

        param_bar.pack_start(Gtk.Label(label="Above:"), False, False, 0)
        self.layer_above_combo = Gtk.ComboBoxText()
        for t in LAYER_MODE_LABELS:
            self.layer_above_combo.append_text(t)
        self.layer_above_combo.set_active(self._layer_above_mode)
        self.layer_above_combo.connect("changed", self._on_layer_ref_changed)
        param_bar.pack_start(self.layer_above_combo, False, False, 0)

        param_bar.pack_start(Gtk.Label(label="Below:"), False, False, 0)
        self.layer_below_combo = Gtk.ComboBoxText()
        for t in LAYER_MODE_LABELS:
            self.layer_below_combo.append_text(t)
        self.layer_below_combo.set_active(self._layer_below_mode)
        self.layer_below_combo.connect("changed", self._on_layer_ref_changed)
        param_bar.pack_start(self.layer_below_combo, False, False, 0)

        content_area.pack_start(param_bar, False, False, 0)

        # Row 2: actions (history + smoothing, then destructive ones last).
        action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.undo_btn = Gtk.Button(label="↩ Undo")
        self.undo_btn.set_tooltip_text("Undo the last mesh edit (Ctrl+Z)")
        self.undo_btn.connect("clicked", lambda b: self._do_undo())
        action_bar.pack_start(self.undo_btn, False, False, 0)

        self.redo_btn = Gtk.Button(label="↪ Redo")
        self.redo_btn.set_tooltip_text("Redo the last undone edit (Ctrl+Shift+Z or Ctrl+Y)")
        self.redo_btn.connect("clicked", lambda b: self._do_redo())
        action_bar.pack_start(self.redo_btn, False, False, 0)

        self._update_history_buttons()

        relax_btn = Gtk.Button(label="Smooth")
        self.relax_btn = relax_btn
        relax_btn.connect("clicked", self.on_smooth_clicked)
        action_bar.pack_start(relax_btn, False, False, 0)

        # View toggles live next to Undo/Redo (top of the canvas).
        self.grid_toggle = Gtk.ToggleButton(label="Show Grid (H)")
        self.grid_toggle.set_active(True)
        self.grid_toggle.connect("toggled", self.on_toggle_grid)
        action_bar.pack_start(self.grid_toggle, False, False, 0)

        self.ghost_toggle = Gtk.ToggleButton(label="Ghost Original")
        self.ghost_toggle.connect("toggled", self.on_toggle_ghost)
        action_bar.pack_start(self.ghost_toggle, False, False, 0)

        self.split_handles_toggle = Gtk.ToggleButton(label="Split Handles")
        self.split_handles_toggle.connect("toggled", self.on_toggle_split_handles)
        action_bar.pack_start(self.split_handles_toggle, False, False, 0)

        # Viewport controls (zoom / maximize / opacity) join the view toggles.
        fit_btn = Gtk.Button(label="Fit")
        fit_btn.connect("clicked", lambda b: self.fit_to_view())
        action_bar.pack_start(fit_btn, False, False, 0)

        zoom_btn = Gtk.Button(label="100%")
        zoom_btn.connect("clicked", lambda b: self.set_zoom(1.0))
        action_bar.pack_start(zoom_btn, False, False, 0)

        self._maximize_btn = Gtk.Button(label="Maximize")
        self._maximize_btn.set_tooltip_text(
            "Maximize / restore the window (view auto-fits)")
        self._maximize_btn.connect("clicked", self._toggle_maximize)
        action_bar.pack_start(self._maximize_btn, False, False, 0)

        self.zoom_label = Gtk.Label(label="100%")
        action_bar.pack_start(self.zoom_label, False, False, 0)

        # Preview opacity slider: fades the warped image so reference layers
        # (or the canvas) show through.
        self.opacity_adj = Gtk.Adjustment(value=100.0, lower=10.0, upper=100.0,
                                          step_increment=1.0,
                                          page_increment=10.0)
        opacity_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL,
                                  adjustment=self.opacity_adj)
        opacity_scale.set_size_request(120, -1)
        opacity_scale.set_draw_value(True)
        opacity_scale.set_value_pos(Gtk.PositionType.RIGHT)
        opacity_scale.set_tooltip_text("Fade the preview image")
        opacity_scale.connect("value-changed", self._on_opacity_changed)
        action_bar.pack_start(Gtk.Label(label="Opacity"), False, False, 0)
        action_bar.pack_start(opacity_scale, False, False, 0)

        # Destructive actions kept separate at the end of the row.
        action_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 4)

        self.puppet_clear_btn = Gtk.Button(label="Clear Pins")
        self.puppet_clear_btn.set_tooltip_text("Remove all puppet pins")
        self.puppet_clear_btn.connect("clicked", self.on_clear_pins_clicked)
        action_bar.pack_start(self.puppet_clear_btn, False, False, 0)

        reset_btn = Gtk.Button(label="Reset")
        reset_btn.connect("clicked", self.on_reset_clicked)
        action_bar.pack_start(reset_btn, False, False, 0)

        content_area.pack_start(action_bar, False, False, 0)

        split_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        split_bar.pack_start(Gtk.Label(label="<b>Split Warp:</b>", use_markup=True),
                             False, False, 0)
        self.split_btns = {}
        for key, label, tip in (
                ("v", "|  Vertical",   "Insert a vertical grid line (adds a column)"),
                ("h", "\u2014  Horizontal", "Insert a horizontal grid line (adds a row)"),
                ("x", "+  Both",       "Insert a vertical and a horizontal line at once")):
            b = Gtk.ToggleButton(label=label)
            b.set_tooltip_text(tip + ". Hover to preview, click to insert, Esc to exit.")
            b.connect("toggled", self.on_split_toggled, key)
            split_bar.pack_start(b, False, False, 0)
            self.split_btns[key] = b
        self.even_btn = Gtk.Button(label="Even Spacing")
        self.even_btn.set_tooltip_text(
            "Redistribute the grid lines evenly (keeps the current warp, approximately)")
        self.even_btn.connect("clicked", self.on_even_spacing_clicked)
        split_bar.pack_start(self.even_btn, False, False, 0)
        # Selection-based vertex distribution (needs >= 3 selected vertices).
        self.dist_sel_btns = []
        for axis, label, tip in (
                ("x", "Dist X", "Distribute selected vertices evenly along X "
                                "(endpoints stay fixed; needs >= 3 selected)"),
                ("y", "Dist Y", "Distribute selected vertices evenly along Y "
                                "(endpoints stay fixed; needs >= 3 selected)")):
            b = Gtk.Button(label=label)
            b.set_tooltip_text(tip)
            b.connect("clicked", lambda btn, a=axis: self._on_distribute_clicked(a))
            split_bar.pack_start(b, False, False, 0)
            self.dist_sel_btns.append(b)
        self._update_distribute_buttons()
        content_area.pack_start(split_bar, False, False, 0)

        self.drawing_area = Gtk.DrawingArea()
        self.drawing_area.set_can_focus(True)
        self.drawing_area.set_size_request(680, 500)
        self.drawing_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK |
            Gdk.EventMask.BUTTON_RELEASE_MASK |
            Gdk.EventMask.POINTER_MOTION_MASK |
            Gdk.EventMask.SCROLL_MASK |
            Gdk.EventMask.KEY_PRESS_MASK |
            Gdk.EventMask.KEY_RELEASE_MASK |
            Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.drawing_area.connect("draw", self.on_draw)
        self.drawing_area.connect("button-press-event", self.on_button_press)
        self.drawing_area.connect("button-release-event", self.on_button_release)
        self.drawing_area.connect("motion-notify-event", self.on_motion_notify)
        self.drawing_area.connect("scroll-event", self.on_scroll)
        self.drawing_area.connect("key-release-event", self.on_key_release)
        self.drawing_area.connect("leave-notify-event", self.on_leave_notify)

        frame = Gtk.Frame()
        frame.set_shadow_type(Gtk.ShadowType.IN)
        frame.add(self.drawing_area)
        content_area.pack_start(frame, True, True, 0)

        # Bottom bar: control hints only.
        bottom_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.status_label = Gtk.Label(
            label="Grid: drag points · Shift multi · Ctrl+Z undo · wheel pan · Ctrl+wheel zoom. Puppet: click empty add pin, drag move, right-click delete.")
        self.status_label.set_xalign(0.0)
        bottom_box.pack_start(self.status_label, True, True, 0)

        self._default_status = self.status_label.get_text()
        content_area.pack_start(bottom_box, False, False, 0)
        self.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        self.add_button("_OK",     Gtk.ResponseType.OK)

        self.show_all()
        self._update_mode_ui()
        # Auto-fit the viewport when the WM maximizes/restores the window.
        self.connect("window-state-event", self._on_window_state)

    def _update_mode_ui(self):
        puppet = (self.mode == self.MODE_PUPPET)
        # Split tools stay available in Puppet mode too (req: Split usable there).
        for w in list(self.split_btns.values()) + [self.even_btn]:
            w.set_sensitive(True)
        for w in (self.puppet_label, self.puppet_radius_scale, self.puppet_clear_btn):
            w.set_sensitive(puppet)
        for w in (self.preset_combo, self.orient_toggle, self.bend_scale,
                  self.h_dist_scale, self.v_dist_scale,
                  self.falloff_check, self.radius_scale, self.relax_btn):
            w.set_sensitive(not puppet)
        self._update_distribute_buttons()

    def scale_uniform(self, factor):
        """Scale the whole grid mesh uniformly by ``factor`` about its center.

        Row/column topology is untouched; the source→destination mapping stays
        consistent because the original mesh is rebuilt from the scaled axes.
        Handle tangents are scaled too so curve proportions survive.
        ``lock_boundary`` keeps the outermost axis rows/columns fixed.
        Integrates with Undo/Redo via :meth:`_finish_edit`.  Zoom is a pure
        viewport transform and is deliberately not affected here."""
        if factor <= 0:
            return False
        if self.mode != self.MODE_GRID or len(self.grid) == 0:
            return False
        before = self._capture_state()
        cx = (min(self.xs) + max(self.xs)) * 0.5
        cy = (min(self.ys) + max(self.ys)) * 0.5
        lock = bool(self.lock_boundary)
        self.xs = _scale_axis(self.xs, factor, cx, lock_ends=lock)
        self.ys = _scale_axis(self.ys, factor, cy, lock_ends=lock)
        nv = len(self.grid) // 2
        snap = list(self.grid) if lock else None
        for i in range(nv):
            gx = cx + (self.grid[2 * i] - cx) * factor
            gy = cy + (self.grid[2 * i + 1] - cy) * factor
            self.grid[2 * i] = gx
            self.grid[2 * i + 1] = gy
            if lock and self.is_boundary_vertex(i):
                self.grid[2 * i] = snap[2 * i]
                self.grid[2 * i + 1] = snap[2 * i + 1]
        self.handles = [h * factor for h in self.handles]
        self._handles_seq += 1
        self._finish_edit(before)
        return True

    def _update_distribute_buttons(self):
        grid = getattr(self, "mode", 0) == self.MODE_GRID
        valid = grid and len(getattr(self, "selected_indices", set())) >= 3
        for b in getattr(self, "dist_sel_btns", ()):
            b.set_sensitive(valid)

    def _on_distribute_clicked(self, axis):
        self.distribute_selection(axis)
        self._update_distribute_buttons()

    def distribute_selection(self, axis='x'):
        """Evenly redistribute selected vertices along ``axis`` ('x' or 'y').

        Endpoints (extremes along the axis) stay fixed; intermediate
        selections are repositioned at equal intervals. Requires >= 3
        selected vertices. With ``lock_boundary`` on, boundary vertices
        in the selection stay put. Mirrored symmetry counterparts of
        moved vertices follow the mirrored delta.
        Returns True if the mesh changed."""
        if axis not in ('x', 'y') or len(self.grid) == 0:
            return False
        nv = len(self.grid) // 2
        idxs = sorted(i for i in self.selected_indices if 0 <= i < nv)
        if len(idxs) < 3:
            return False
        ai = 0 if axis == 'x' else 1
        coords = [self.grid[2 * i + ai] for i in idxs]
        lo, hi = min(coords), max(coords)
        movable = idxs[1:-1]
        if self.lock_boundary:
            movable = [i for i in movable if not self.is_boundary_vertex(i)]
        if not movable or hi <= lo:
            return False
        new = _distribute_slots(lo, hi, len(movable))
        before = self._capture_state()
        moved = 0
        for i, val in zip(movable, new):
            old = self.grid[2 * i + ai]
            if abs(old - val) > 1e-12:
                self.grid[2 * i + ai] = val
                self._mirror_delta_vertex(i, old, val, axis, idxs)
                moved += 1
        if not moved:
            return False
        self._finish_edit(before)
        return True

    def _mirror_delta_vertex(self, i, old, new, axis, sel):
        """Apply the mirrored translation to ``i``'s symmetry counterpart."""
        mode = getattr(self, 'symmetry_mode', 0)
        if mode not in (1, 2):
            return
        m = self.get_mirror_vertex_index(i)
        nv = len(self.grid) // 2
        if m is None or not (0 <= m < nv) or m in sel:
            return
        delta = float(new) - old
        dx = delta if axis == 'x' else 0.0
        dy = delta if axis == 'y' else 0.0
        mdx, mdy = _mirror_delta(mode, dx, dy)
        self.grid[2 * m] += mdx
        self.grid[2 * m + 1] += mdy

    # ==================================================================
    # C-backed mesh operations
    # ==================================================================

    def _rebuild_grid_from_pins(self):
        if not self.pins:
            self.grid = _copy_grid(self.orig_grid)
        else:
            n_v = len(self.orig_grid) // 2
            flat = []
            for p in self.pins:
                flat.extend(p.to_list())
            pins_arr = (ctypes.c_double * len(flat))(*flat)
            out = _new_grid(n_v)
            _core.mesh_rbf_build(
                self.orig_grid, n_v,
                pins_arr, len(self.pins),
                float(self.puppet_radius),
                out)
            if self.lock_boundary:
                for i in range(n_v):
                    if self.is_boundary_vertex(i):
                        out[2 * i] = self.orig_grid[2 * i]
                        out[2 * i + 1] = self.orig_grid[2 * i + 1]
            self.grid = out
        self._mesh_seq += 1
        self.drawing_area.queue_draw()

    def _sync_handles(self):
        """Keep ``self.handles`` aligned with the current vertex count."""
        n = 8 * self._nv()
        if len(self.handles) != n:
            self.handles = (self.handles + [0.0] * n)[:n]
            self._handles_seq += 1

    def _handles_info(self):
        """(has_handles, touched_verts) cached by ``_handles_seq``.

        ``touched_verts`` lists vertices with at least one nonzero handle
        float; both are computed once per handle edit instead of re-scanning
        the whole handle list on every render frame."""
        hs = int(self._handles_seq)
        cache = getattr(self, '_handles_info_cache', None)
        if cache is not None and cache[0] == hs:
            return cache[1], cache[2]
        has = any(self.handles)
        nv = len(self.handles) // 8
        touched = [i for i in range(nv)
                   if any(abs(v) > 1e-9 for v in self.handles[8 * i:8 * i + 8])]
        self._handles_info_cache = (hs, has, touched)
        return has, touched

    def _effective_mesh(self, subdiv=None):
        """Mesh fed to the C core: (grid, cols, rows, xs, ys, orig_grid).

        Uses Coons-patch tessellation while any handle is nonzero in GRID
        mode; otherwise returns the control mesh unchanged. Cached on
        ``(subdiv, _mesh_seq, _handles_seq)``. Grid/orig are cached as
        ctypes arrays so the render loop never rebuilds them per frame.
        Always uses :data:`HANDLE_SUBDIV` (even while dragging): the C core
        tessellates with OpenMP fast enough that the surface and the curved
        ``curve_to`` overlay stay pixel-identical during and after a drag."""
        self._sync_handles()
        if subdiv is None:
            subdiv = HANDLE_SUBDIV
        key = (subdiv, int(self._mesh_seq), int(self._handles_seq))
        cache = getattr(self, '_eff_mesh_cache', None)
        if cache is not None and cache[0] == key:
            return self._eff_mesh_cache[1]

        def _ctypes_if_list(seq):
            return seq if isinstance(seq, ctypes.Array) else _darr(seq)

        # Zero-copy handles: reuse the ctypes mirror across frames while
        # dragging a handle (it only changes when _handles_seq bumps).
        hs = int(self._handles_seq)
        hc = getattr(self, '_handles_c', None)
        if hc is not None and hc[0] == hs:
            handles_c = hc[1]
        else:
            handles_c = _darr(self.handles)
            self._handles_c = (hs, handles_c)

        if self.mode == self.MODE_GRID and self._handles_info()[0]:
            # Reuse the tessellation output buffer across frames: its size
            # only changes when the mesh shape does.
            n_out = 2 * (self.cols * subdiv + 1) * (self.rows * subdiv + 1)
            ob = getattr(self, '_coons_out_buf', None)
            dense = (
                coons_tessellate_native(
                    self.grid if isinstance(self.grid, ctypes.Array)
                    else _darr(self.grid),
                    handles_c, self.cols, self.rows, subdiv,
                    as_ctypes=True,
                    out_buf=ob if ob is not None and len(ob) == n_out
                    else None)
                if subdiv > 1 else None)
            if dense is None:
                grid, xs, ys = mesh_tessellate(
                    list(self.grid), list(handles_c),
                    self.xs, self.ys, self.cols, self.rows, subdiv)
                grid = _ctypes_if_list(grid)
            else:
                grid = dense
                self._coons_out_buf = dense
            # The dense source axes (and the rectified 'orig' grid) only
            # change when the control mesh changes; while dragging handles
            # xs/ys stay fixed, so reuse the cached ctypes buffers instead
            # of rebuilding them each frame (native or pure-Python path).
            axis_key = (subdiv, len(self.xs), len(self.ys),
                        tuple(self.xs), tuple(self.ys))
            oc = getattr(self, '_eff_orig_cache', None)
            if oc is not None and oc[0] == axis_key:
                dc, dr, xs_c, ys_c, orig_c = oc[1]
            else:
                xs, ys = _dense_source_axes(self.xs, self.ys,
                                            self.cols, self.rows, subdiv)
                dc, dr = len(xs) - 1, len(ys) - 1
                xs_c, ys_c = _ctypes_if_list(xs), _ctypes_if_list(ys)
                orig_c = _build_dense_orig(dc, dr, xs, ys)
                self._eff_orig_cache = (axis_key,
                                        (dc, dr, xs_c, ys_c, orig_c))
            result = (grid, dc, dr, xs_c, ys_c, orig_c)
        else:
            # No handles: pass the live arrays straight through (the C call
            # is synchronous, so no extra copies are needed - grid/orig are
            # already ctypes; only the plain-list axes get converted once).
            result = (_ctypes_if_list(self.grid), self.cols, self.rows,
                      _ctypes_if_list(self.xs), _ctypes_if_list(self.ys),
                      _ctypes_if_list(self.orig_grid))
        self._eff_mesh_cache = (key, result)
        return result

    def find_handle_at_screen(self, sx, sy, hit_radius=12.0):
        """(vertex index, direction) whose Bezier tip is closest to
        (sx, sy), else None. Direction: 0=L, 1=R, 2=U, 3=D."""
        if self.mode != self.MODE_GRID or self.grid is None:
            return None
        g, h = self.grid, self.handles
        z = self.zoom
        ox = self.pan_x + self.pad_left * z
        oy = self.pan_y + self.pad_top * z
        best = None
        best_d = hit_radius * hit_radius
        for i in range(len(g) // 2):
            for d in range(4):
                pos = self._handle_world_pos(i, d)
                if pos is None:
                    continue
                hx, hy = pos
                tx = hx * z + ox - sx
                ty = hy * z + oy - sy
                d2 = tx * tx + ty * ty
                if d2 <= best_d and (best is None or d2 < best_d):
                    best_d = d2
                    best = (i, d)
        return best

    def _handle_anchor(self, i, d):
        """Vertex index adjacent to ``i`` in direction ``d``, or None when
        that edge does not exist (border vertex).

        ``d``: 0=L, 1=R, 2=U, 3=D."""
        cols1 = self.cols + 1
        r, c = divmod(i, cols1)
        if d == 0:
            return i - 1 if c > 0 else None
        if d == 1:
            return i + 1 if c < self.cols else None
        if d == 2:
            return i - cols1 if r > 0 else None
        return i + cols1 if r < self.rows else None

    def _anchor_point(self, i, d):
        """Bezier control anchor ``p + (p_nbr - p)/3`` for edge ``(i, i+d)``.

        Falls back to ``p_i`` when no adjacent edge exists in direction ``d``.
        """
        n = self._handle_anchor(i, d)
        x0, y0 = self.grid[2 * i], self.grid[2 * i + 1]
        if n is None:
            return (x0, y0)
        x1, y1 = self.grid[2 * n], self.grid[2 * n + 1]
        return (x0 + (x1 - x0) / 3.0, y0 + (y1 - y0) / 3.0)

    def _handle_world_pos(self, i, d):
        """World position of the Bezier control point of vertex ``i`` in
        direction ``d``: ``p + (p_nbr - p)/3 + h_d``; None when the adjacent
        edge does not exist."""
        if self._handle_anchor(i, d) is None:
            return None
        b = 8 * i + 2 * d
        ax, ay = self._anchor_point(i, d)
        return (ax + self.handles[b], ay + self.handles[b + 1])

    def _tip_pos(self, i, d):
        """World position of the handle tip of vertex ``i`` in direction
        ``d``, falling back to the vertex itself when the adjacent edge
        does not exist (unlike :meth:`_handle_world_pos`, never None)."""
        p = self._handle_world_pos(i, d)
        if p is not None:
            return p
        ax, ay = self._anchor_point(i, d)
        b = 8 * i + 2 * d
        return (ax + self.handles[b], ay + self.handles[b + 1])

    def _drag_handle_to(self, idx, d, wx, wy, shift=None):
        """Move the ``d``-th handle tip of vertex ``idx`` to (wx, wy).

        ``d``: 0=L, 1=R, 2=U, 3=D (see :data:`HANDLE_L`..:data:`HANDLE_D`).

        ``self.handle_mode`` selects the coupling for the opposite grip
        ``L<->R`` / ``U<->D`` (see :data:`HANDLE_MODES`):

        * ``'symmetric'`` (default): mirrors ``(hx, hy) -> (-hx, -hy)``,
          equal lengths — G1 through the vertex.
        * ``'smooth'``: opposite direction of the dragged handle, but the
          opposite grip keeps its own length.
        * ``'independent'``: only the dragged grip moves.

        Split mode (toggle on, or Shift held) always wins and behaves as
        ``'independent'``."""
        if shift is None:
            shift = bool(getattr(self, '_handle_shift', False))
        mode = getattr(self, 'handle_mode', 'symmetric')
        split = (mode == 'independent'
                 or not getattr(self, 'linked_handles', True) or shift)
        b = 8 * idx + 2 * d
        ax, ay = self._anchor_point(idx, d)
        hx, hy = wx - ax, wy - ay
        self.handles[b] = hx
        self.handles[b + 1] = hy
        if not split:
            ob = 8 * idx + 2 * (d ^ 1)
            ohx, ohy = self.handles[ob], self.handles[ob + 1]
            if mode == 'smooth':
                nhx, nhy = _smooth_opposite(hx, hy, ohx, ohy)
            else:
                nhx, nhy = -hx, -hy
            self.handles[ob] = nhx
            self.handles[ob + 1] = nhy
        self._handles_seq += 1
        return (idx, d)

    def _resample_grid(self, new_cols, new_rows, new_xs, new_ys):
        """Resample the warped mesh onto new source lines (position-based)."""
        out = _new_grid((new_cols + 1) * (new_rows + 1))
        _core.mesh_resample_grid(
            self.grid, self.cols, self.rows,
            _darr(self.xs), _darr(self.ys),
            out, new_cols, new_rows,
            _darr(new_xs), _darr(new_ys))
        return out

    def _smooth_grid(self):
        _core.mesh_smooth_grid(
            self.grid, self.cols, self.rows,
            0.4, 1 if self.lock_boundary else 0,
            _darr(self.xs), _darr(self.ys))
        self._mesh_seq += 1

    def cycle_handle_mode(self):
        """Rotate through the handle-coupling modes and return the new one."""
        cur = getattr(self, 'handle_mode', 'symmetric')
        nxt = HANDLE_MODES[
            (HANDLE_MODES.index(cur) + 1) % len(HANDLE_MODES)]
        self.handle_mode = nxt
        status = getattr(self, 'status_label', None)
        if status is not None:
            status.set_text('Handles: ' + nxt)
        return nxt

    def _render_warp_c(self, use_vp=False, below=None, above=None):
        """Render the warped layer into ``_dst_surface``.

        ``below``/``above`` are ``(surf, ox, oy, sx, sy)`` reference tuples
        from :meth:`_ref_surface_with_offset`.  Both ``None`` + vp path ->
        plain vp pass; refs + vp-refs symbol available -> one multithreaded
        C pass composites bg -> below -> warp -> above."""
        self._refresh_preview_surface()
        src_surf = self._preview_surface
        src_w, src_h = src_surf.get_width(), src_surf.get_height()

        if self._preview_ptr is None:
            self._preview_ptr = _surface_ptr(src_surf)

        self._dst_surface.flush()

        grid, cols, rows, _xs, _ys, orig = self._effective_mesh()
        grid_c = _darr(grid) if not isinstance(grid, ctypes.Array) else grid
        orig_c = _darr(orig) if not isinstance(orig, ctypes.Array) else orig

        if use_vp and _HAS_VP_RENDER:
            if (_HAS_VP_RENDER_REFS and (below is not None or above is not None)):
                def _ref(r):
                    if r is None:
                        return ctypes.c_void_p(0), 0, 0, 0.0, 0.0, 0.0, 0.0
                    surf, ox, oy, sx, sy = r[:5]
                    ptr = _surface_ptr(surf)
                    return (ctypes.c_void_p(ptr) if ptr else ctypes.c_void_p(0),
                            surf.get_width(), surf.get_height(),
                            float(ox), float(oy), float(sx), float(sy))
                bptr, bw, bh, box, boy, bsx, bsy = _ref(below)
                aptr, aw, ah, aox, aoy, asx, asy = _ref(above)
                _core.mesh_preview_render_vp_refs(
                    self._dst_ptr, self._dst_w, self._dst_h,
                    self._preview_ptr, src_w, src_h,
                    grid_c,
                    orig_c,
                    cols, rows,
                    float(self.pad_left), float(self.pad_top),
                    self._preview_sx_scale, self._preview_sy_scale,
                    float(self.zoom), float(self.pan_x), float(self.pan_y),
                    int(self.canvas_w), int(self.canvas_h),
                    1 if self.show_checker else 0,
                    bptr, bw, bh, box, boy, bsx, bsy,
                    aptr, aw, ah, aox, aoy, asx, asy)
            else:
                _core.mesh_preview_render_vp(
                    self._dst_ptr, self._dst_w, self._dst_h,
                    self._preview_ptr, src_w, src_h,
                    grid_c,
                    orig_c,
                    cols, rows,
                    float(self.pad_left), float(self.pad_top),
                    self._preview_sx_scale, self._preview_sy_scale,
                    float(self.zoom), float(self.pan_x), float(self.pan_y),
                    int(self.canvas_w), int(self.canvas_h),
                    1 if self.show_checker else 0)
        else:
            _core.mesh_preview_render(
                self._dst_ptr, self._dst_w, self._dst_h,
                self._preview_ptr, src_w, src_h,
                grid_c,
                orig_c,
                cols, rows,
                float(self.pad_left), float(self.pad_top),
                self._preview_sx_scale, self._preview_sy_scale,
                float(self.zoom), float(self.pan_x), float(self.pan_y))
        self._dst_surface.mark_dirty()

    # ==================================================================
    # Surfaces
    # ==================================================================

    # ==================================================================
    # Layer reference preview (read-only background overlays)
    # ==================================================================

    def _build_layer_stack(self):
        """Snapshot layer geometry once at dialog open (never modified)."""
        try:
            layers = list(self.image.get_layers())
        except Exception:
            return
        layers.reverse()                 # front-to-back -> bottom-to-top
        for l in layers:
            try:
                offs = l.get_offsets()
                dx, dy = (offs[1], offs[2]) if len(offs) >= 3 else (offs[0], offs[1])
                w, h = l.get_width(), l.get_height()
                vis = bool(l.get_visible())
            except Exception:
                continue
            self._layer_info.append({'layer': l, 'dx': dx, 'dy': dy,
                                     'w': w, 'h': h, 'visible': vis})

    def _selected_layer_index(self):
        for i, info in enumerate(self._layer_info):
            if info['layer'] is self.drawable:
                return i
        return -1

    def _layer_pixels_for(self, idx):
        if idx in self._layer_pixels:
            return self._layer_pixels[idx][0]
        surf = None
        data = None
        info = self._layer_info[idx]
        try:
            rect = Gegl.Rectangle.new(0, 0, info['w'], info['h'])
            buf = info['layer'].get_buffer()
            data = bytearray(buf.get(rect, 1.0, "cairo-ARGB32",
                                     Gegl.AbyssPolicy.NONE))
            if info['w'] > 0 and info['h'] > 0:
                surf = cairo.ImageSurface.create_for_data(
                    data, cairo.FORMAT_ARGB32, info['w'], info['h'],
                    info['w'] * 4)
        except Exception:
            surf = None
        self._layer_pixels[idx] = (surf, data)
        return surf

    def _ref_surface_with_offset(self, side):
        """Flattened visual of visible reference layers on one side.

        Returns ``(surf, min_x, min_y, scale_x, scale_y)`` where
        ``min_x``/``min_y`` are the surface's top-left corner in base-layer
        coordinates and ``scale_x``/``scale_y`` map surface pixels to world
        units (``world = pixel / scale``), or ``None`` when the mode is off /
        no layer was chosen.  The surface covers the union bbox of the chosen
        layers, so references larger than the warp canvas keep their
        overhanging parts; huge unions are downscaled to MAX_PREVIEW_DIM to
        bound composite cost on large images."""
        mode = (self._layer_above_mode if side > 0 else self._layer_below_mode)
        if mode == LAYER_MODE_OFF:
            return None
        cached = self._ref_cache.get(side)
        if cached is not None and cached[0] == mode:
            return cached[1]
        entries = [(i, info['visible']) for i, info in enumerate(self._layer_info)]
        sel = self._selected_layer_index()
        chosen = (select_side_layers(entries, sel, side, mode)
                  if sel >= 0 else [])
        # Reference layers are drawn in the editing layer's own coordinate
        # frame: shift by the base drawable's offset so a layer whose origin
        # is not (0, 0) still lines up with the warped canvas.
        base = self._layer_info[sel] if 0 <= sel < len(self._layer_info) else None
        base_dx, base_dy = (base['dx'], base['dy']) if base else (0, 0)
        rects = []
        for entry in chosen:
            i = entry[0] if isinstance(entry, tuple) else entry
            info = self._layer_info[i]
            w, h = info['w'], info['h']
            if w <= 0 or h <= 0:
                continue
            x, y = info['dx'] - base_dx, info['dy'] - base_dy
            rects.append((x, y, x + w, y + h))
        if not rects:
            return None
        min_x = min(r[0] for r in rects)
        min_y = min(r[1] for r in rects)
        uw = max(r[2] for r in rects) - min_x
        uh = max(r[3] for r in rects) - min_y
        # Downscale huge unions so compositing stays bounded on big images.
        cap = float(getattr(self, 'MAX_PREVIEW_DIM', 2048))
        f = 1.0
        if uw > cap or uh > cap:
            f = cap / float(max(uw, uh))
        tw = max(1, int(uw * f))
        th = max(1, int(uh * f))
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, tw, th)
        ctx = cairo.Context(surf)
        sx = tw / float(uw)
        sy = th / float(uh)
        if f < 1.0:
            ctx.scale(sx, sy)
            try:
                ctx.set_filter(cairo.FILTER_GOOD)
            except Exception:
                pass
        for entry in chosen:
            i = entry[0] if isinstance(entry, tuple) else entry
            info = self._layer_info[i]
            w, h = info['w'], info['h']
            if w <= 0 or h <= 0:
                continue
            s = self._layer_pixels_for(i)
            if s is not None:
                ctx.set_source_surface(s, info['dx'] - base_dx - min_x,
                                       info['dy'] - base_dy - min_y)
                ctx.paint()
        surf.flush()
        result = (surf, min_x, min_y, sx, sy)
        self._ref_cache[side] = (mode, result)
        return result

    def _ref_surface(self, side):
        """Reference surface only (no offset); see _ref_surface_with_offset."""
        res = self._ref_surface_with_offset(side)
        return res[0] if res is not None else None

    def _ref_c_info(self, side):
        """Full reference-layer info for the single-pass C compositor.

        Returns ``(surf, min_x, min_y, scale_x, scale_y, ptr)`` or ``None``;
        ``ptr`` is the pixel address passed straight into C."""
        res = self._ref_surface_with_offset(side)
        if res is None:
            return None
        surf, min_x, min_y, sx, sy = res
        return (surf, min_x, min_y, sx, sy, _surface_ptr(surf))

    def _get_composed_source(self):
        """Source surface with reference layers composited under/over base."""
        below = self._ref_surface_with_offset(-1)
        above = self._ref_surface_with_offset(+1)
        if below is None and above is None:
            return self._get_full_src_surface()
        key = ((id(below), below[1], below[2], below[3], below[4]) if below else None,
               (id(above), above[1], above[2], above[3], above[4]) if above else None)
        if self._composed_key == key and self._composed_surface is not None:
            return self._composed_surface
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32,
                                  self.canvas_w, self.canvas_h)
        ctx = cairo.Context(surf)
        # Reference surfaces may be downscaled; scale back to world units.
        if below is not None:
            ctx.save()
            ctx.translate(below[1], below[2])
            ctx.scale(1.0 / below[3], 1.0 / below[4])
            ctx.set_source_surface(below[0], 0, 0)
            ctx.paint()
            ctx.restore()
        ctx.set_source_surface(self._get_full_src_surface(), 0, 0)
        ctx.paint()
        if above is not None:
            ctx.save()
            ctx.translate(above[1], above[2])
            ctx.scale(1.0 / above[3], 1.0 / above[4])
            ctx.set_source_surface(above[0], 0, 0)
            ctx.paint()
            ctx.restore()
        surf.flush()
        self._composed_key = key
        self._composed_surface = surf
        return surf

    def _on_layer_ref_changed(self, combo):
        idx = combo.get_active() or 0
        if combo is self.layer_above_combo:
            self._layer_above_mode = idx
        else:
            self._layer_below_mode = idx
        self._ref_cache.clear()
        self._composed_key = None
        self._preview_surface = None
        self._preview_key = None
        da = getattr(self, 'drawing_area', None)
        if da is not None:
            da.queue_draw()

    @staticmethod
    def _read_lowres(buf, cw, ch, cap):
        """Downscaled ARGB32 snapshot of the whole layer as a cairo surface,
        or None when GEGL's output size is not what we expect (caller then
        falls back to the full-resolution read)."""
        try:
            f = float(cap) / float(max(cw, ch))
            rect = Gegl.Rectangle.new(0, 0, cw, ch)
            data = bytes(buf.get(rect, f, "cairo-ARGB32",
                                 Gegl.AbyssPolicy.NONE))
            n = len(data)
            ws = {int(cw * f), int(cw * f) + 1, int(round(cw * f))}
            hs = {int(ch * f), int(ch * f) + 1, int(round(ch * f))}
            for w in sorted(ws):
                for h in sorted(hs):
                    if w > 0 and h > 0 and w * h * 4 == n:
                        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
                        surf.get_data()[:] = data
                        surf.mark_dirty()
                        return surf
        except Exception:
            traceback.print_exc()
        return None

    def _get_full_src_surface(self):
        if self._lowres_surface is not None:
            return self._lowres_surface
        if self._full_src_surface is None:
            self._full_src_surface = cairo.ImageSurface(
                cairo.FORMAT_ARGB32, self.canvas_w, self.canvas_h)
            self._full_src_surface.get_data()[:] = self.raw_src_pixels
            self._full_src_surface.mark_dirty()
            self.raw_src_pixels = None
        return self._full_src_surface

    def _refresh_preview_surface(self):
        """Build the preview surface ONCE at MAX_PREVIEW_DIM resolution.

        Deliberately independent of ``self.zoom`` and the widget allocation
        so that mouse-wheel zoom reuses the cached surface instead of
        rescaling the huge source image (e.g. 9746x3416) with FILTER_GOOD
        on every zoom step."""
        cw, ch = float(self.canvas_w), float(self.canvas_h)
        cap = self.MAX_PREVIEW_DIM
        if cw > cap or ch > cap:
            f = cap / max(cw, ch)
            tw = max(1, int(cw * f))
            th = max(1, int(ch * f))
        else:
            tw, th = max(1, int(cw)), max(1, int(ch))

        lr = self._lowres_surface
        if lr is not None:
            if self._preview_surface is lr:
                return
            self._preview_surface  = lr
            self._preview_key      = ("lowres", lr.get_width(), lr.get_height())
            self._preview_sx_scale = lr.get_width()  / self.canvas_w
            self._preview_sy_scale = lr.get_height() / self.canvas_h
            self._preview_ptr      = None
            return

        key = (tw, th)
        if self._preview_key == key and self._preview_surface is not None:
            return

        # Only the selected layer's own pixels go through the warp; the
        # reference layers are drawn unwarped in on_draw().
        full = self._get_full_src_surface()
        if tw >= self.canvas_w and th >= self.canvas_h:
            surf = full
        else:
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, tw, th)
            c = cairo.Context(surf)
            c.scale(tw / cw, th / ch)
            c.set_source_surface(full, 0, 0)
            c.get_source().set_filter(cairo.FILTER_GOOD)
            c.paint()
            surf.flush()

        self._preview_surface  = surf
        self._preview_key      = key
        self._preview_sx_scale = surf.get_width()  / self.canvas_w
        self._preview_sy_scale = surf.get_height() / self.canvas_h
        self._preview_ptr      = None

    def _ensure_dst_surface(self, w, h):
        if self._dst_surface is not None and self._dst_w == w and self._dst_h == h:
            return
        self._dst_w, self._dst_h = w, h
        self._dst_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        self._dst_ptr = _surface_ptr(self._dst_surface)

    # ==================================================================
    # Mode / preset handlers
    # ==================================================================

    def on_mode_toggled(self, btn):
        if self._updating_ui or not btn.get_active():
            return
        new_mode = self.MODE_PUPPET if btn is self.mode_puppet_btn else self.MODE_GRID
        if new_mode == self.mode:
            return
        self._push_undo()
        if new_mode == self.MODE_PUPPET:
            # Keep cols/rows/xs/ys untouched: Puppet mirrors the Grid topology
            # (including any Split Warp lines) instead of forcing a >= 12x12 mesh.
            if self.pins:
                self._rebuild_grid_from_pins()
        self.mode = new_mode
        self.active_index = None
        self.active_pin_index = None
        self.hovered_index = None
        self.hovered_pin_index = None
        self._update_mode_ui()
        self.drawing_area.queue_draw()

    def on_preset_changed(self, combo):
        if self.updating_ui_preset or self.mode == self.MODE_PUPPET:
            return
        new_preset = combo.get_active_text()
        if new_preset != "Custom":
            self._push_undo()
        self.current_preset = new_preset
        if self.current_preset != "Custom":
            self.apply_current_preset_to_grid()

    def on_orient_toggled(self, btn):
        if self.mode == self.MODE_PUPPET:
            return
        if self.current_preset != "Custom":
            self._push_undo()
        self.is_vertical_preset = btn.get_active()
        if self.current_preset != "Custom":
            self.apply_current_preset_to_grid()

    def on_preset_param_changed(self, scale):
        self.bend_val   = self.bend_scale.get_value()   / 100.0
        self.h_dist_val = self.h_dist_scale.get_value() / 100.0
        self.v_dist_val = self.v_dist_scale.get_value() / 100.0
        if self.current_preset == "Custom" or self.mode == self.MODE_PUPPET:
            return
        if self._preset_timer is not None:
            GLib.source_remove(self._preset_timer)
        self._preset_timer = GLib.timeout_add(16, self._apply_preset_deferred)

    def _apply_preset_deferred(self):
        self._preset_timer = None
        if self._dead:
            return False
        self.apply_current_preset_to_grid()
        return False

    def set_preset_to_custom(self):
        if self.current_preset != "Custom":
            self.updating_ui_preset = True
            self.current_preset = "Custom"
            self.preset_combo.set_active(0)
            self.updating_ui_preset = False

    def apply_current_preset_to_grid(self):
        if self.current_preset == "Custom":
            return
        if self.pins:
            self.pins = []
        b, hd, vd, iv = (self.bend_val, self.h_dist_val,
                         self.v_dist_val, self.is_vertical_preset)
        for r in range(self.rows + 1):
            vn = self.ys[r] / float(self.height)
            for c in range(self.cols + 1):
                un = self.xs[c] / float(self.width)
                uw, vw = evaluate_warp_preset(
                    self.current_preset, un, vn,
                    bend=b, h_dist=hd, v_dist=vd, is_vertical=iv)
                idx = r * (self.cols + 1) + c
                self.grid[2 * idx] = uw * self.width
                self.grid[2 * idx + 1] = vw * self.height
        self._mesh_seq += 1
        self.drawing_area.queue_draw()

    # ------------------------------------------------------------------
    # User presets (JSON files)
    # ------------------------------------------------------------------

    def _preset_file_dialog(self, action, default_name=None):
        directory = user_preset_dir()
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError:
            directory = os.path.expanduser("~")
        dlg = Gtk.FileChooserDialog(
            title=("Save mesh preset" if action == Gtk.FileChooserAction.SAVE
                   else "Load mesh preset"),
            parent=self, action=action)
        flt = Gtk.FileFilter()
        flt.set_name("Mesh warp presets (*.json)")
        flt.add_pattern("*.json")
        dlg.add_filter(flt)
        dlg.set_default_response(Gtk.ResponseType.OK)
        fname = None
        if action == Gtk.FileChooserAction.SAVE:
            dlg.set_current_name(default_name or "mesh.json")
        else:
            try:
                dlg.set_current_folder(directory)
            except Exception:
                pass
        resp = dlg.run()
        if resp == Gtk.ResponseType.OK:
            if action == Gtk.FileChooserAction.SAVE:
                fname = dlg.get_filename()
                if fname and not fname.lower().endswith(".json"):
                    fname += ".json"
            else:
                fobj = dlg.get_file()
                fname = fobj.get_path() if fobj else None
        dlg.destroy()
        return fname

    def on_save_mesh_clicked(self, btn):
        state = self._capture_state()
        g = state['grid']
        state['grid'] = [[g[2 * i], g[2 * i + 1]] for i in range(len(g) // 2)]
        state['mode'] = ('puppet' if state.get('mode') == self.MODE_PUPPET
                         else 'grid')
        default_name = (self.current_preset + ".json"
                        if self.current_preset != "Custom" else "mesh.json")
        fname = self._preset_file_dialog(Gtk.FileChooserAction.SAVE,
                                         default_name)
        if not fname:
            return
        ok = save_user_preset(fname, state, self.width, self.height)
        GLib.idle_add(self._set_status,
                      "Mesh preset saved." if ok
                      else "Mesh preset: could not save file.")

    def on_load_mesh_clicked(self, btn):
        fname = self._preset_file_dialog(Gtk.FileChooserAction.OPEN)
        if not fname:
            return
        st = load_user_preset(fname, self.width, self.height)
        if st is None:
            GLib.idle_add(self._set_status,
                          "Mesh preset: invalid or corrupt file.")
            return
        st['mode'] = (self.MODE_PUPPET if st.get('mode') == 'puppet'
                      else self.MODE_GRID)
        st['grid'] = _grid_from_pairs(st['grid'])
        self._push_undo()
        self._apply_undo_state(st)
        GLib.idle_add(self._set_status,
                      "Mesh preset loaded (Undo restores previous mesh).")

    def on_puppet_radius_changed(self, scale):
        self.puppet_radius = scale.get_value()
        if self.mode == self.MODE_PUPPET and self.pins:
            self._rebuild_grid_from_pins()
        else:
            self.drawing_area.queue_draw()

    def on_clear_pins_clicked(self, btn):
        self._push_undo()
        self.pins = []
        if self.mode == self.MODE_PUPPET:
            self._rebuild_grid_from_pins()
        else:
            self.drawing_area.queue_draw()

    # ==================================================================
    # Grid handlers
    # ==================================================================

    def on_cols_changed(self, spin):
        if self._updating_ui:
            return
        nc = int(spin.get_value())
        if nc == self.cols:
            return
        self._push_undo()
        nxs = uniform_axis(self.width, nc)      # spinner resets split lines on this axis
        resampled = self._resample_grid(nc, self.rows, nxs, self.ys)
        self.cols = nc
        self.xs = nxs
        self.rebuild_orig_mesh()
        self.grid = resampled
        self._mesh_seq += 1
        self.selected_indices.clear()
        self.active_index = None
        self.hovered_index = None
        if self.mode == self.MODE_PUPPET and self.pins:
            self._rebuild_grid_from_pins()
        else:
            self.drawing_area.queue_draw()

    def on_rows_changed(self, spin):
        if self._updating_ui:
            return
        nr = int(spin.get_value())
        if nr == self.rows:
            return
        self._push_undo()
        nys = uniform_axis(self.height, nr)     # spinner resets split lines on this axis
        resampled = self._resample_grid(self.cols, nr, self.xs, nys)
        self.rows = nr
        self.ys = nys
        self.rebuild_orig_mesh()
        self.grid = resampled
        self._mesh_seq += 1
        self.selected_indices.clear()
        self.active_index = None
        self.hovered_index = None
        if self.mode == self.MODE_PUPPET and self.pins:
            self._rebuild_grid_from_pins()
        else:
            self.drawing_area.queue_draw()

    def on_lock_boundary_toggled(self, btn):
        self.lock_boundary = btn.get_active()
        if self.mode == self.MODE_PUPPET and self.pins:
            self._rebuild_grid_from_pins()
        self.drawing_area.queue_draw()

    def on_falloff_toggled(self, btn):
        self.use_falloff = btn.get_active()
        self.drawing_area.queue_draw()

    def on_radius_changed(self, scale):
        self.falloff_radius = scale.get_value()
        self.drawing_area.queue_draw()

    def on_symmetry_changed(self, combo):
        self.symmetry_mode = combo.get_active()
        self.drawing_area.queue_draw()

    def on_toggle_grid(self, btn):
        self.show_grid = btn.get_active()
        self.drawing_area.queue_draw()

    def on_toggle_ghost(self, btn):
        self.show_ghost = btn.get_active()
        self.drawing_area.queue_draw()

    def on_toggle_split_handles(self, btn):
        # Toggle ON -> Split Handles (each grip moves independently);
        # OFF -> Linked Handles (opposite grips mirror across the vertex).
        self.linked_handles = not btn.get_active()
        self.drawing_area.queue_draw()

    def _on_opacity_changed(self, adj):
        self._opacity = max(0.05, float(adj.get_value()) / 100.0)
        self.drawing_area.queue_draw()

    def on_smooth_clicked(self, btn):
        if self.mode == self.MODE_PUPPET:
            return
        self._push_undo()
        self.set_preset_to_custom()
        if self.pins:
            self.pins = []
        self._smooth_grid()
        self.drawing_area.queue_draw()

    def on_reset_clicked(self, btn):
        self._push_undo()
        self.pins = []
        n_h = 8 * self._nv()
        if len(self.handles) != n_h or any(abs(v) > 1e-9 for v in self.handles):
            self.handles = [0.0] * n_h
            self._handles_seq += 1
        if self.mode == self.MODE_PUPPET:
            self._rebuild_grid_from_pins()
        else:
            self.set_preset_to_custom()
            self.grid = _copy_grid(self.orig_grid)
            self.selected_indices.clear()
            self._mesh_seq += 1
            self.drawing_area.queue_draw()

    # ==================================================================
    # Viewport
    # ==================================================================

    def screen_to_world(self, sx, sy):
        return ((sx - self.pan_x) / self.zoom, (sy - self.pan_y) / self.zoom)

    def world_to_screen(self, wx, wy):
        return (wx * self.zoom + self.pan_x, wy * self.zoom + self.pan_y)

    def fit_to_view(self):
        alloc = self.drawing_area.get_allocation()
        dw = alloc.width if alloc.width > 50 else 680
        dh = alloc.height if alloc.height > 50 else 500
        margin = 40.0
        aw = max(50.0, dw - margin * 2)
        ah = max(50.0, dh - margin * 2)
        self.zoom = min(aw / self.canvas_w, ah / self.canvas_h, 2.0)
        self.pan_x = (dw - self.canvas_w * self.zoom) / 2.0
        self.pan_y = (dh - self.canvas_h * self.zoom) / 2.0
        if hasattr(self, 'zoom_label'):
            self.zoom_label.set_text(f"{int(round(self.zoom * 100))}%")
        self.drawing_area.queue_draw()

    def set_zoom(self, new_zoom, cx=None, cy=None):
        new_zoom = max(0.05, min(10.0, new_zoom))
        if cx is None or cy is None:
            alloc = self.drawing_area.get_allocation()
            cx, cy = alloc.width / 2.0, alloc.height / 2.0
        self.pan_x = cx - (cx - self.pan_x) * (new_zoom / self.zoom)
        self.pan_y = cy - (cy - self.pan_y) * (new_zoom / self.zoom)
        self.zoom = new_zoom
        self.zoom_label.set_text(f"{int(round(self.zoom * 100))}%")
        self.drawing_area.queue_draw()

    # ==================================================================
    # Fast vectorized hit test
    # ==================================================================

    def find_vertex_at_screen(self, sx, sy, hit_radius=10.0):
        if self.mode != self.MODE_GRID or self.grid is None or len(self.grid) == 0:
            return None
        g = self.grid
        z, ox, oy = self.zoom, self.pan_x + self.pad_left * self.zoom, self.pan_y + self.pad_top * self.zoom
        best = None
        best_d = hit_radius * hit_radius
        for i in range(len(g) // 2):
            dx = g[2 * i] * z + ox - sx
            dy = g[2 * i + 1] * z + oy - sy
            d = dx * dx + dy * dy
            if d <= best_d:
                best_d = d
                best = i
        return best

    def find_pin_at_screen(self, sx, sy, hit_radius=14.0):
        if self.mode != self.MODE_PUPPET:
            return None
        best = None
        best_dsq = hit_radius * hit_radius
        for i, pin in enumerate(self.pins):
            px, py = self.world_to_screen(pin.dx + self.pad_left, pin.dy + self.pad_top)
            dsq = (sx - px) ** 2 + (sy - py) ** 2
            if dsq <= best_dsq:
                best_dsq = dsq
                best = i
        return best

    def is_boundary_vertex(self, idx):
        c = idx % (self.cols + 1)
        r = idx // (self.cols + 1)
        return (r == 0 or r == self.rows or c == 0 or c == self.cols)

    def get_mirror_vertex_index(self, idx):
        c = idx % (self.cols + 1)
        r = idx // (self.cols + 1)
        if self.symmetry_mode == 1 and axis_is_symmetric(self.xs, self.width):
            return r * (self.cols + 1) + (self.cols - c)
        if self.symmetry_mode == 2 and axis_is_symmetric(self.ys, self.height):
            return (self.rows - r) * (self.cols + 1) + c
        return None

    # ==================================================================
    # Mouse & Drag Coalescing
    # ==================================================================

    def _prepare_grid_drag(self):
        n = len(self.grid) // 2
        direct_w = [0.0] * n
        start = self.drag_start_grid
        ax, ay = start[2 * self.active_index], start[2 * self.active_index + 1]
        radius = self.falloff_radius

        for i in range(n):
            if self.lock_boundary and self.is_boundary_vertex(i):
                continue
            if i in self.selected_indices:
                direct_w[i] = 1.0
            elif self.use_falloff:
                ox, oy = start[2 * i], start[2 * i + 1]
                d = math.hypot(ox - ax, oy - ay)
                if d <= radius:
                    direct_w[i] = 0.5 * (1.0 + math.cos(math.pi * d / radius))

        if self.symmetry_mode == 0:
            self._drag_active = [(i, w, w) for i, w in enumerate(direct_w) if w != 0.0]
            return

        dx_mul = [0.0] * n
        dy_mul = [0.0] * n
        ac = self.active_index % (self.cols + 1)
        ar = self.active_index // (self.cols + 1)

        for i in range(n):
            m = self.get_mirror_vertex_index(i)
            if m is None or m >= n or m == i:
                dx_mul[i] = direct_w[i]
                dy_mul[i] = direct_w[i]
            elif i < m:
                wi, wm = direct_w[i], direct_w[m]
                if wi == 0.0 and wm == 0.0:
                    continue
                if wi > wm:
                    drv, mir, w = i, m, wi
                elif wm > wi:
                    drv, mir, w = m, i, wm
                else:
                    if self.symmetry_mode == 1:
                        ci = i % (self.cols + 1)
                        same_side = (ci <= self.cols / 2.0) == (ac <= self.cols / 2.0)
                    else:
                        ri = i // (self.cols + 1)
                        same_side = (ri <= self.rows / 2.0) == (ar <= self.rows / 2.0)
                    drv, mir, w = (i, m, wi) if same_side else (m, i, wm)

                dx_mul[drv] = w
                dy_mul[drv] = w
                if not (self.lock_boundary and self.is_boundary_vertex(mir)):
                    if self.symmetry_mode == 1:
                        dx_mul[mir] = -w
                        dy_mul[mir] =  w
                    else:
                        dx_mul[mir] =  w
                        dy_mul[mir] = -w

        self._drag_active = [(i, dx_mul[i], dy_mul[i]) for i in range(n)
                             if dx_mul[i] != 0.0 or dy_mul[i] != 0.0]

    def _find_sym_pin(self, x, y, exclude=None):
        """Index of a pin whose *original* (sx, sy) is within 4 px of (x, y),
        or None when symmetry is off / no pair exists."""
        if getattr(self, 'symmetry_mode', 0) not in (1, 2):
            return None
        for j, p in enumerate(self.pins):
            if j != exclude and math.hypot(p.sx - x, p.sy - y) <= 4.0:
                return j
        return None

    def _delete_pin_pair(self, hit):
        """Remove pin ``hit`` plus its mirrored partner under symmetry."""
        idxs = [hit]
        m = _mirror_pin_pos(self.pins[hit].sx, self.pins[hit].sy,
                            self.width, self.height,
                            getattr(self, 'symmetry_mode', 0))
        if m is not None:
            j = self._find_sym_pin(m[0], m[1], exclude=hit)
            if j is not None:
                idxs.append(j)
        for j in sorted(idxs, reverse=True):
            del self.pins[j]

    def _apply_drag_xy(self, sx, sy):
        if self.is_dragging_handles and self.active_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            cur_wx, cur_wy = self.screen_to_world(sx, sy)
            wx = cur_wx - self.pad_left
            wy = cur_wy - self.pad_top
            hdir = getattr(self, 'active_handle_dir', None) or 0
            v = self.active_index
            tip = self._tip_pos(v, hdir)
            if getattr(self, '_drag_ctrl', False):
                ax, ay = self._anchor_point(v, hdir)
                wx, wy = _constrain_angle(ax, ay, wx, wy)
            self._drag_handle_to(v, hdir, wx, wy)
            mode = getattr(self, 'symmetry_mode', 0)
            if mode in (1, 2):
                m = self.get_mirror_vertex_index(v)
                mtip = self._tip_pos(m, hdir) if m is not None else None
                if m != v and mtip is not None:
                    mdx, mdy = _mirror_delta(mode, wx - tip[0], wy - tip[1])
                    self._drag_handle_to(m, hdir, mtip[0] + mdx, mtip[1] + mdy)
            self.drawing_area.queue_draw()
            return

        if self.is_dragging_pins and self.active_pin_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            wx, wy = self.screen_to_world(sx, sy)
            pin = self.pins[self.active_pin_index]
            pin.dx = wx - self.pad_left
            pin.dy = wy - self.pad_top
            if getattr(self, 'symmetry_mode', 0) in (1, 2):
                # Partner located from *original* positions: a long drag of the
                # active pin must not lose the pair.
                m0 = _mirror_pin_pos(pin.sx, pin.sy, self.width, self.height,
                                     self.symmetry_mode)
                if m0 is not None:
                    j = self._find_sym_pin(m0[0], m0[1], exclude=self.active_pin_index)
                    if j is not None:
                        mp = _mirror_pin_pos(pin.dx, pin.dy, self.width, self.height,
                                             self.symmetry_mode)
                        self.pins[j].dx = mp[0]
                        self.pins[j].dy = mp[1]
            self._rebuild_grid_from_pins()
            return

        if self.is_dragging_points and self.active_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            cur_wx, cur_wy = self.screen_to_world(sx, sy)
            dx = cur_wx - self.drag_mouse_start[0]
            dy = cur_wy - self.drag_mouse_start[1]
            if getattr(self, '_drag_ctrl', False):
                dx, dy = _constrain_angle(0.0, 0.0, dx, dy)
            g = self.grid
            s = self.drag_start_grid
            for i, mx, my in (self._drag_active or ()):
                g[2 * i] = s[2 * i] + mx * dx
                g[2 * i + 1] = s[2 * i + 1] + my * dy
            self._mesh_seq += 1
            self.drawing_area.queue_draw()

    def _flush_drag(self):
        self._drag_timer = None
        if self._dead:
            return False
        xy = self._pending_drag_xy
        self._pending_drag_xy = None
        if xy is not None:
            self._last_drag_t = time.monotonic()
            self._apply_drag_xy(xy[0], xy[1])
        return False

    # ==================================================================
    # Split Warp
    # ==================================================================

    def _set_status(self, text):
        if hasattr(self, "status_label"):
            self.status_label.set_text(text)

    def _set_split_mode(self, mode):
        self.split_mode = mode
        self.split_hover = None
        self._split_ui_lock = True
        try:
            for k, b in self.split_btns.items():
                b.set_active(k == mode)
        finally:
            self._split_ui_lock = False
        try:
            win = self.drawing_area.get_window()
            if win is not None:
                if mode:
                    win.set_cursor(Gdk.Cursor.new_for_display(
                        win.get_display(), Gdk.CursorType.CROSSHAIR))
                else:
                    win.set_cursor(None)
        except Exception:
            pass
        self._set_status(
            "Split Warp: click inserts; Shift-click adds a partial line; "
            "Ctrl-click deletes the nearest line; Esc to exit."
            if mode else self._default_status)
        self.drawing_area.queue_draw()

    def on_split_toggled(self, btn, key):
        if self._split_ui_lock:
            return
        self._set_split_mode(key if btn.get_active() else None)

    def _cell_split_source(self, sx, sy):
        """Screen point -> source-space (x, y) under it, or None outside the mesh."""
        wx, wy = self.screen_to_world(sx, sy)
        hit = locate_in_mesh(self.grid, self.cols, self.rows,
                             wx - self.pad_left, wy - self.pad_top)
        if hit is None:
            return None
        r, c, u, v = hit
        x = self.xs[c] + u * (self.xs[c + 1] - self.xs[c])
        y = self.ys[r] + v * (self.ys[r + 1] - self.ys[r])
        return x, y

    def _split_targets(self, x, y, partial=False):
        """Source coordinates of the lines a click at (x, y) would insert
        (including the mirrored line when symmetry is on and the axis is symmetric).

        With ``partial`` the inserted line only spans the cell under the click
        (T-junctions); each entry is then ``(pos, span)`` with span=(j0, j1)."""
        xs_t, ys_t = [], []
        if self.split_mode in ('v', 'x') and self.cols < MAX_GRID_LINES \
                and axis_insert_pos(self.xs, x) is not None:
            span = None
            if partial:
                span = (cell_span_bounds(self.ys, y)[0],
                        cell_span_bounds(self.ys, y)[0] + 1)
            xs_t.append((x, span))
            mx = self.width - x
            if (self.symmetry_mode == 1 and axis_is_symmetric(self.xs, self.width)
                    and abs(mx - x) > MIN_SPLIT_GAP and len(xs_t) + self.cols < MAX_GRID_LINES):
                xs_t.append((mx, span))
        if self.split_mode in ('h', 'x') and self.rows < MAX_GRID_LINES \
                and axis_insert_pos(self.ys, y) is not None:
            span = None
            if partial:
                c0 = cell_span_bounds(self.xs, x)[0]
                span = (c0, c0 + 1)
            ys_t.append((y, span))
            my = self.height - y
            if (self.symmetry_mode == 2 and axis_is_symmetric(self.ys, self.height)
                    and abs(my - y) > MIN_SPLIT_GAP and len(ys_t) + self.rows < MAX_GRID_LINES):
                ys_t.append((my, span))
        return xs_t, ys_t

    def _split_insert_x(self, x, span=None):
        pos = axis_insert_pos(self.xs, x)
        if pos is None or self.cols >= MAX_GRID_LINES:
            return False
        i, t = pos
        flat = grid_insert_column(list(self.grid), self.cols, self.rows, i, t, span)
        self.grid = _darr(flat)
        self.xs = self.xs[:i + 1] + [float(x)] + self.xs[i + 1:]
        self.cols += 1
        return True

    def _split_insert_y(self, y, span=None):
        pos = axis_insert_pos(self.ys, y)
        if pos is None or self.rows >= MAX_GRID_LINES:
            return False
        j, t = pos
        flat = grid_insert_row(list(self.grid), self.cols, self.rows, j, t, span)
        self.grid = _darr(flat)
        self.ys = self.ys[:j + 1] + [float(y)] + self.ys[j + 1:]
        self.rows += 1
        return True

    def _split_delete(self, axis, idx):
        """Merge away interior divider slot ``idx`` (undoable)."""
        if axis == 'x':
            if not (0 < idx < self.cols):
                return False
            before = self._capture_state()
            flat = grid_delete_column(list(self.grid), self.cols, self.rows, idx)
            self.xs = self.xs[:idx] + self.xs[idx + 1:]
            self.cols -= 1
        else:
            if not (0 < idx < self.rows):
                return False
            before = self._capture_state()
            flat = grid_delete_row(list(self.grid), self.cols, self.rows, idx)
            self.ys = self.ys[:idx] + self.ys[idx + 1:]
            self.rows -= 1
        self.grid = _darr(flat)
        self._finish_edit(before)
        return True

    def _finish_edit(self, before):
        """Push undo state and refresh everything after a mesh edit."""
        self._undo_stack.append(before)
        if len(self._undo_stack) > 64:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._update_history_buttons()
        self.rebuild_orig_mesh()
        if self.mode == self.MODE_PUPPET:
            self._rebuild_grid_from_pins()
        else:
            self._mesh_seq += 1
        self.selected_indices.clear()
        self.active_index = None
        self.hovered_index = None
        self._updating_ui = True
        try:
            self.cols_spin.set_value(self.cols)
            self.rows_spin.set_value(self.rows)
        finally:
            self._updating_ui = False
        self.drawing_area.queue_draw()

    def _apply_split(self, x, y, partial=False, ctrl=False):
        """Insert divider lines at (x, y); with ``ctrl`` delete the nearest one,
        with ``partial`` insert a T-junction line spanning only one cell."""
        if ctrl:
            target = self._find_delete_target(x, y)
            if target is None:
                self._set_status("Split Warp: no divider line near the pointer.")
                return False
            return self._split_delete(target[0], target[1])
        xs_t, ys_t = self._split_targets(x, y, partial=partial)
        if not xs_t and not ys_t:
            self._set_status("Split Warp: too close to an existing line (or grid is full).")
            return False
        before = self._capture_state()
        changed = False
        for xv, span in xs_t:
            changed |= self._split_insert_x(xv, span)
        for yv, span in ys_t:
            changed |= self._split_insert_y(yv, span)
        if not changed:
            return False
        self._finish_edit(before)
        return True

    def _find_delete_target(self, sx, sy):
        """Nearest interior divider line to source point (sx, sy), or None."""
        threshold = 9.0 / max(1e-6, self.zoom)
        return find_nearest_split_line(self.grid, self.cols, self.rows,
                                       sx, sy, threshold)

    def on_even_spacing_clicked(self, btn):
        nxs = uniform_axis(self.width, self.cols)
        nys = uniform_axis(self.height, self.rows)
        if axis_is_uniform(self.xs, self.width) and axis_is_uniform(self.ys, self.height):
            return
        self._push_undo()
        resampled = self._resample_grid(self.cols, self.rows, nxs, nys)
        self.xs, self.ys = nxs, nys
        self.rebuild_orig_mesh()
        if self.mode == self.MODE_PUPPET:
            self._rebuild_grid_from_pins()
        else:
            self.grid = resampled
            self._mesh_seq += 1
        self.selected_indices.clear()
        self.active_index = None
        self.hovered_index = None
        self.drawing_area.queue_draw()

    def _draw_split_preview(self, cr):
        if self.split_hover is None:
            return
        g, cols, rows = self.grid, self.cols, self.rows
        stride = cols + 1
        cr.save()
        if self.split_ctrl:
            target = self._find_delete_target(*self.split_hover)
            if target is not None:
                axis, idx = target
                cr.set_source_rgba(1.0, 0.25, 0.2, 0.95)
                cr.set_line_width(max(1.5, 2.5 / self.zoom))
                cr.new_path()
                if axis == 'x':
                    for r in range(rows + 1):
                        k = (r * stride + idx) * 2
                        if r == 0:
                            cr.move_to(g[k], g[k + 1])
                        else:
                            cr.line_to(g[k], g[k + 1])
                else:
                    for c in range(cols + 1):
                        k = (idx * stride + c) * 2
                        if c == 0:
                            cr.move_to(g[k], g[k + 1])
                        else:
                            cr.line_to(g[k], g[k + 1])
                cr.stroke()
            cr.restore()
            return
        xs_t, ys_t = self._split_targets(*self.split_hover, partial=self.split_shift)
        if not xs_t and not ys_t:
            cr.restore()
            return
        cr.set_source_rgba(1.0, 0.8, 0.1, 0.95)
        cr.set_line_width(max(1.5, 2.0 / self.zoom))
        cr.set_dash([6.0 / self.zoom, 4.0 / self.zoom])
        for x, span in xs_t:
            i, t = axis_insert_pos(self.xs, x)
            r0, r1 = span if span else (0, rows)
            for r in range(r0, r1 + 1):
                a = (r * stride + i) * 2
                b = a + 2
                px = g[a] + t * (g[b] - g[a])
                py = g[a + 1] + t * (g[b + 1] - g[a + 1])
                if r == r0:
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
        for y, span in ys_t:
            j, t = axis_insert_pos(self.ys, y)
            c0, c1 = span if span else (0, cols)
            for c in range(c0, c1 + 1):
                a = (j * stride + c) * 2
                b = ((j + 1) * stride + c) * 2
                px = g[a] + t * (g[b] - g[a])
                py = g[a + 1] + t * (g[b + 1] - g[a + 1])
                if c == c0:
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
        cr.restore()

    def on_button_press(self, widget, event):
        self.drawing_area.grab_focus()
        if event.button == 2 or (event.button == 1 and self.space_pressed):
            self.is_panning = True
            self.pan_start_x = event.x - self.pan_x
            self.pan_start_y = event.y - self.pan_y
            return True
        if self.mode == self.MODE_PUPPET:
            return self._on_puppet_press(event)
        return self._on_grid_press(event)

    def _on_puppet_press(self, event):
        if event.button == 1 and self.split_mode:
            pt = self._cell_split_source(event.x, event.y)
            if pt is not None:
                partial = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
                ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
                self._apply_split(pt[0], pt[1], partial=partial, ctrl=ctrl)
            return True
        if event.button == 3:
            hit = self.find_pin_at_screen(event.x, event.y)
            if hit is not None:
                self._push_undo()
                self._delete_pin_pair(hit)
                self.active_pin_index = None
                self.hovered_pin_index = None
                self._rebuild_grid_from_pins()
            return True
        if event.button == 1:
            hit = self.find_pin_at_screen(event.x, event.y)
            is_shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
            if hit is None:
                wx, wy = self.screen_to_world(event.x, event.y)
                wx -= self.pad_left
                wy -= self.pad_top
                margin = 200.0
                if (wx < -margin or wx > self.width + margin or
                        wy < -margin or wy > self.height + margin):
                    return True
                self._push_undo()
                idx = len(self.pins)
                self.pins.append(Pin(wx, wy))
                if self.symmetry_mode in (1, 2):
                    m = _mirror_pin_pos(wx, wy, self.width, self.height,
                                        self.symmetry_mode)
                    if m is not None and math.hypot(m[0] - wx, m[1] - wy) > 2.0:
                        self.pins.append(Pin(m[0], m[1]))
                self.active_pin_index = idx
                self._drag_pushed = True
                if not is_shift:
                    self.is_dragging_pins = True
                self._rebuild_grid_from_pins()
                return True
            self.active_pin_index = hit
            self.hovered_pin_index = hit
            self.is_dragging_pins = True
            self._drag_pushed = False
            self.drawing_area.queue_draw()
            return True
        return False

    def _on_grid_press(self, event):
        # Shift held while pressing -> snap drag onto the 8 constraint rays.
        self._drag_ctrl = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        if event.button == 1 and self.split_mode:
            pt = self._cell_split_source(event.x, event.y)
            if pt is not None:
                partial = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
                ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
                self._apply_split(pt[0], pt[1], partial=partial, ctrl=ctrl)
            return True
        if event.button == 3:
            hit = self.find_vertex_at_screen(event.x, event.y, 12.0)
            if hit is not None:
                self._push_undo()
                self.set_preset_to_custom()
                self._reset_vertex(hit)
                mirror = self.get_mirror_vertex_index(hit)
                if mirror is not None and mirror < self._nv():
                    self._reset_vertex(mirror)
                self._mesh_seq += 1
                self.drawing_area.queue_draw()
            return True
        if event.button == 1:
            alt = bool(event.state & Gdk.ModifierType.MOD1_MASK)
            if alt:
                self._handle_shift = bool(
                    event.state & Gdk.ModifierType.SHIFT_MASK)
                hit_h = self.find_handle_at_screen(event.x, event.y, 12.0)
                if hit_h is not None:
                    self.set_preset_to_custom()
                    self.active_index, self.active_handle_dir = hit_h
                    self.is_dragging_handles = True
                    self._drag_pushed = False
                    self.drawing_area.queue_draw()
                    return True
            hit = self.find_vertex_at_screen(event.x, event.y, 10.0)
            is_shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
            if hit is not None:
                if self.lock_boundary and self.is_boundary_vertex(hit):
                    return True
                if self.pins:
                    self.pins = []
                    self.hovered_pin_index = None
                self.set_preset_to_custom()
                if is_shift:
                    if hit in self.selected_indices:
                        self.selected_indices.remove(hit)
                    else:
                        self.selected_indices.add(hit)
                elif hit not in self.selected_indices:
                    self.selected_indices = {hit}
                self._update_distribute_buttons()
                self.active_index = hit
                self.is_dragging_points = True
                self._drag_pushed = False
                wx, wy = self.screen_to_world(event.x, event.y)
                self.drag_mouse_start = (wx, wy)
                self.drag_start_grid = _copy_grid(self.grid)
                self._prepare_grid_drag()
                self.drawing_area.queue_draw()
                return True
            if not is_shift:
                self.selected_indices.clear()
            self.is_box_selecting = True
            wx, wy = self.screen_to_world(event.x, event.y)
            self.box_start = (wx - self.pad_left, wy - self.pad_top)
            self.box_current = (wx - self.pad_left, wy - self.pad_top)
            self.drawing_area.queue_draw()
            return True
        return False

    def on_button_release(self, widget, event):
        if self._drag_timer is not None:
            try:
                GLib.source_remove(self._drag_timer)
            except Exception:
                pass
            self._drag_timer = None

        if self._pending_drag_xy is not None:
            xy = self._pending_drag_xy
            self._pending_drag_xy = None
            self._apply_drag_xy(xy[0], xy[1])

        if event.button == 2 or (event.button == 1 and self.is_panning):
            self.is_panning = False
        if event.button == 1 and self.is_dragging_pins:
            self.is_dragging_pins = False
            self.active_pin_index = None
            self._drag_pushed = False
        if event.button == 1 and self.is_dragging_points:
            self.is_dragging_points = False
            self.active_index = None
            self._drag_pushed = False
            self._drag_active = None
        if event.button == 1 and self.is_dragging_handles:
            self.is_dragging_handles = False
            self.active_index = None
            self.active_handle_dir = None
            self._drag_pushed = False
        if event.button == 1 and self.is_box_selecting:
            self.is_box_selecting = False
            bx0 = min(self.box_start[0], self.box_current[0])
            bx1 = max(self.box_start[0], self.box_current[0])
            by0 = min(self.box_start[1], self.box_current[1])
            by1 = max(self.box_start[1], self.box_current[1])
            for i in range(self._nv()):
                if self.lock_boundary and self.is_boundary_vertex(i):
                    continue
                wx, wy = self.grid[2 * i], self.grid[2 * i + 1]
                if bx0 <= wx <= bx1 and by0 <= wy <= by1:
                    self.selected_indices.add(i)
        self._update_distribute_buttons()
        self.drawing_area.queue_draw()
        return True

    def on_motion_notify(self, widget, event):
        if self.is_panning:
            self.pan_x = event.x - self.pan_start_x
            self.pan_y = event.y - self.pan_start_y
            self.drawing_area.queue_draw()
            return True
        if self.is_box_selecting:
            wx, wy = self.screen_to_world(event.x, event.y)
            self.box_current = (wx - self.pad_left, wy - self.pad_top)
            self.drawing_area.queue_draw()
            return True

        if ((self.is_dragging_pins and self.active_pin_index is not None) or
                (self.is_dragging_points and self.active_index is not None) or
                (self.is_dragging_handles and self.active_index is not None)):
            now = time.monotonic()
            min_dt = max(0.012, min(0.050, self._tick_ms * 0.0011))
            if self._drag_timer is None and (now - self._last_drag_t) >= min_dt:
                self._last_drag_t = now
                self._apply_drag_xy(event.x, event.y)
            else:
                self._pending_drag_xy = (event.x, event.y)
                if self._drag_timer is None:
                    delay = max(12, int((min_dt - (now - self._last_drag_t)) * 1000.0))
                    self._drag_timer = GLib.timeout_add(delay, self._flush_drag)
            return True

        if self.split_mode:
            self.split_hover = self._cell_split_source(event.x, event.y)
            self.split_shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
            self.split_ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
            self.drawing_area.queue_draw()
            return False

        if self.mode == self.MODE_PUPPET:
            hit = self.find_pin_at_screen(event.x, event.y)
            if hit != self.hovered_pin_index:
                self.hovered_pin_index = hit
                self.drawing_area.queue_draw()
        else:
            hit = self.find_vertex_at_screen(event.x, event.y)
            if hit != self.hovered_index:
                self.hovered_index = hit
                self.drawing_area.queue_draw()
        return False

    # Fallback pan distance (screen px) for notched wheel events that
    # carry no pixel delta.
    _SCROLL_STEP_PX = 40.0

    def _scroll_delta(self, event):
        """Return ``(dx, dy)`` pan step in screen px for ``event``.

        Prefers ``Gdk.EventScroll.get_scroll_deltas()`` (notch units,
        scaled by :attr:`_SCROLL_STEP_PX`), falls back to the legacy
        ``get_scroll_dx()/get_scroll_dy()``, and finally synthesizes a
        step from the discrete direction (notched wheel / touchpad)."""
        get_deltas = getattr(event, 'get_scroll_deltas', None)
        if get_deltas is not None:
            deltas = get_deltas()
            if deltas:
                has_d, dx, dy = deltas
                if has_d:
                    return (self._SCROLL_STEP_PX * dx,
                            self._SCROLL_STEP_PX * dy)
        get_dx = getattr(event, 'get_scroll_dx', None)
        get_dy = getattr(event, 'get_scroll_dy', None)
        dx = get_dx() if get_dx else 0.0
        dy = get_dy() if get_dy else 0.0
        if dx or dy:
            return dx, dy
        # Notched wheel: synthesize a step from the direction.
        if event.direction == Gdk.ScrollDirection.UP:
            return 0.0, -self._SCROLL_STEP_PX
        if event.direction == Gdk.ScrollDirection.DOWN:
            return 0.0, self._SCROLL_STEP_PX
        if event.direction == Gdk.ScrollDirection.LEFT:
            return -self._SCROLL_STEP_PX, 0.0
        if event.direction == Gdk.ScrollDirection.RIGHT:
            return self._SCROLL_STEP_PX, 0.0
        return 0.0, 0.0

    def on_scroll(self, widget, event):
        """Wheel: vertical pan; Shift+wheel: horizontal pan; Ctrl+wheel: zoom."""
        dx, dy = self._scroll_delta(event)
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl:
            if event.direction == Gdk.ScrollDirection.UP or dy < 0:
                factor = 1.15
            elif event.direction == Gdk.ScrollDirection.DOWN or dy > 0:
                factor = 1 / 1.15
            else:
                return False
            self.set_zoom(self.zoom * factor, event.x, event.y)
            return True

        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        if shift:
            self.pan_x -= dx or dy
        else:
            # Also support two-finger touchpad swipes (dx) without Shift.
            self.pan_x -= dx
            self.pan_y -= dy
        self.drawing_area.queue_draw()
        return True

    def _toggle_maximize(self, btn=None):
        if self.is_maximized():
            self.unmaximize()
        else:
            self.maximize()

    def _on_window_state(self, widget, event):
        maximized = bool(event.new_window_state & Gdk.WindowState.MAXIMIZED)
        if getattr(self, '_maximize_btn', None) is not None:
            self._maximize_btn.set_label("Restore" if maximized else "Maximize")

        if getattr(self, "_dead", False):
            return

        # GDK also emits window-state-event for focus changes (STATE_FOCUSED
        # etc.); only refit on an actual maximize/restore transition so a
        # mouse leaving the dialog never resets the wheel-panned view.
        if maximized == getattr(self, "_max_state", None):
            return
        self._max_state = maximized

        # A single maximize/restore can emit several state events while the
        # WM animates the resize; coalesce into one deferred fit that runs
        # only after get_allocation() reflects the final window size.
        if getattr(self, "_refit_pending", False):
            return
        self._refit_pending = True

        def _do_fit():
            self._refit_pending = False
            if not getattr(self, "_dead", False):
                self.fit_to_view()
            return False  # remove timeout handler

        if hasattr(self, "_dead"):
            try:
                GLib.timeout_add(50, _do_fit)
                return
            except Exception:
                self._refit_pending = False
        self.fit_to_view()

    def _on_dialog_key(self, widget, event):
        key = event.keyval
        focus = getattr(self, 'get_focus', lambda: None)()
        if isinstance(focus, Gtk.Entry):
            return False

        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)

        if ctrl and key in (Gdk.KEY_z, Gdk.KEY_Z):
            return self._do_redo() if shift else self._do_undo()
        if ctrl and key in (Gdk.KEY_y, Gdk.KEY_Y):
            return self._do_redo()

        arrow = {Gdk.KEY_Left: (-1.0, 0.0),
                 Gdk.KEY_Right: (1.0, 0.0),
                 Gdk.KEY_Up: (0.0, -1.0),
                 Gdk.KEY_Down: (0.0, 1.0)}.get(key)
        if arrow is not None:
            targets = set(self.selected_indices)
            if self.active_index is not None:
                targets.add(self.active_index)
            if targets:
                step = _nudge_step(shift=shift, ctrl=ctrl)
                self._push_undo()
                self.set_preset_to_custom()
                for idx in sorted(targets):
                    _nudge_vertex(self.grid, idx,
                                  arrow[0] * step, arrow[1] * step)
                self.rebuild_orig_mesh()
                self._mesh_seq += 1
                self.drawing_area.queue_draw()
                return True

        # Alt+plus / Alt+minus: uniform mesh scaling about the centre.
        alt = bool(event.state & Gdk.ModifierType.MOD1_MASK)
        if alt and key in (Gdk.KEY_plus, Gdk.KEY_equal):
            return self.scale_uniform(1.2)
        if alt and key in (Gdk.KEY_minus, Gdk.KEY_underscore):
            return self.scale_uniform(0.8)

        # M: cycle handle-coupling mode (symmetric / smooth / independent).
        if key in (Gdk.KEY_m, Gdk.KEY_M) and not ctrl:
            self.cycle_handle_mode()
            return True
        # D / V: distribute selected vertices evenly along X / Y.
        if key in (Gdk.KEY_d, Gdk.KEY_D) and not ctrl:
            self._on_distribute_clicked("x")
            return True
        if key in (Gdk.KEY_v, Gdk.KEY_V) and not ctrl:
            self._on_distribute_clicked("y")
            return True

        if key == Gdk.KEY_space:
            self.space_pressed = True; return True
        if key in (Gdk.KEY_h, Gdk.KEY_H) and not ctrl:
            self.grid_toggle.set_active(not self.grid_toggle.get_active()); return True
        if key in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            if self.mode == self.MODE_PUPPET:
                if self.active_pin_index is not None and 0 <= self.active_pin_index < len(self.pins):
                    self._push_undo()
                    self._delete_pin_pair(self.active_pin_index)
                    self.active_pin_index = None
                    self._rebuild_grid_from_pins()
            elif self.selected_indices:
                self._push_undo()
                self.set_preset_to_custom()
                for idx in self.selected_indices:
                    self._reset_vertex(idx)
                self._mesh_seq += 1
                self.drawing_area.queue_draw()
            return True
        if key == Gdk.KEY_Escape:
            if self.split_mode:
                self._set_split_mode(None); return True
            if self.selected_indices:
                self.selected_indices.clear()
                self._update_distribute_buttons()
                self.drawing_area.queue_draw(); return True
            return False
        if key in (Gdk.KEY_plus, Gdk.KEY_equal):       self.set_zoom(self.zoom * 1.25); return True
        if key in (Gdk.KEY_minus, Gdk.KEY_underscore): self.set_zoom(self.zoom / 1.25); return True
        if key == Gdk.KEY_0:
            self.fit_to_view(); return True
        return False

    def on_key_release(self, widget, event):
        if event.keyval == Gdk.KEY_space:
            self.space_pressed = False
            self.is_panning = False
            return True
        return False

    def on_leave_notify(self, widget, event):
        changed = False
        if self.hovered_index is not None:
            self.hovered_index = None; changed = True
        if self.hovered_pin_index is not None:
            self.hovered_pin_index = None; changed = True
        if self.split_hover is not None:
            self.split_hover = None; changed = True
        if changed:
            self.drawing_area.queue_draw()
        return False

    # ==================================================================
    # Canvas rendering
    # ==================================================================

    def _make_checker_pattern(self):
        size = 16
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size * 2, size * 2)
        c = cairo.Context(surf)
        c.set_source_rgb(0.85, 0.85, 0.85); c.paint()
        c.set_source_rgb(0.65, 0.65, 0.65)
        c.rectangle(0, 0, size, size)
        c.rectangle(size, size, size, size)
        c.fill()
        p = cairo.SurfacePattern(surf)
        p.set_extend(cairo.EXTEND_REPEAT)
        self._checker_surf = surf
        return p

    def on_draw(self, widget, cr):
        t0 = time.perf_counter()
        if not getattr(self, "_first_draw_logged", False):
            self._first_draw_logged = True
            _mwlog("dialog: first draw")
            _watch_ack()

        alloc = self.drawing_area.get_allocation()
        w, h = alloc.width, alloc.height
        if w < 2 or h < 2:
            return

        is_dragging = (self.is_dragging_points or self.is_dragging_pins
                       or self.is_dragging_handles or self.is_panning)

        self._ensure_dst_surface(w, h)
        if not getattr(self, "_first_render_logged", False):
            self._first_render_logged = True
            _mwlog("draw: first render start")

        ref_below = self._ref_surface_with_offset(-1)
        ref_above = self._ref_surface_with_offset(+1)
        bx, by = (ref_below[1], ref_below[2]) if ref_below else (0, 0)
        ax, ay = (ref_above[1], ref_above[2]) if ref_above else (0, 0)
        # Opacity fade: composite the warped layer with paint_with_alpha so
        # only the warped image dims; bg, checkerboard and refs stay crisp.
        # The fast C vp-refs pass bakes everything opaque into one surface,
        # so it is skipped whenever alpha blending is active.
        use_alpha = self._opacity < 1.0
        ref_c = (_HAS_VP_RENDER_REFS and not self.show_ghost and not use_alpha
                 and (ref_below is not None or ref_above is not None))
        vp_ok = (not self.show_ghost and _HAS_VP_RENDER and not use_alpha
                 and not ref_c and ref_below is None and ref_above is None)

        if vp_ok:
            self._render_warp_c(use_vp=True)
            cr.set_source_surface(self._dst_surface, 0, 0)
            cr.paint()
        else:
            cr.set_source_rgb(0.13, 0.13, 0.14)
            cr.paint()

            cr.save()
            cr.translate(self.pan_x, self.pan_y)
            cr.scale(self.zoom, self.zoom)
            if self.show_checker:
                cr.save()
                cr.rectangle(0, 0, self.canvas_w, self.canvas_h)
                cr.clip()
                cr.set_source(self._checker_pattern)
                cr.paint()
                cr.restore()
            if ref_below is not None and not ref_c:
                # Refs may be downscaled; map surface pixels back to world
                # units before drawing so the composite stays aligned.
                cr.save()
                cr.translate(bx, by)
                cr.scale(1.0 / ref_below[3], 1.0 / ref_below[4])
                cr.set_source_surface(ref_below[0], 0, 0)
                cr.paint()
                cr.restore()
            if self.show_ghost:
                self._refresh_preview_surface()
                psurf = self._preview_surface
                cr.scale(self.canvas_w / psurf.get_width(),
                         self.canvas_h / psurf.get_height())
                cr.set_source_surface(psurf, 0, 0)
                cr.paint_with_alpha(0.35)
            cr.restore()

            if ref_c:
                # Single multithreaded C pass: bg -> below -> warp -> above.
                self._render_warp_c(use_vp=True,
                                    below=ref_below, above=ref_above)
            else:
                self._render_warp_c(use_vp=False)
            cr.set_source_surface(self._dst_surface, 0, 0)
            if use_alpha:
                cr.paint_with_alpha(self._opacity)
            else:
                cr.paint()

        # Layer refs above the warped layer stay unwarped (like below).
        # With ref_c the C pass already composited both refs in one pass.
        if ref_above is not None and not ref_c:
            cr.save()
            cr.translate(self.pan_x, self.pan_y)
            cr.scale(self.zoom, self.zoom)
            cr.save()
            cr.translate(ax, ay)
            cr.scale(1.0 / ref_above[3], 1.0 / ref_above[4])
            cr.set_source_surface(ref_above[0], 0, 0)
            cr.paint()
            cr.restore()
            cr.restore()

        cr.save()
        cr.translate(self.pan_x, self.pan_y)
        cr.scale(self.zoom, self.zoom)
        if self.show_grid:
            self.draw_mesh_overlay(cr, fast=is_dragging)
        if self.mode == self.MODE_PUPPET:
            self.draw_puppet_pins(cr)
        cr.restore()

        if self.is_box_selecting:
            self.draw_marquee_box(cr)

        dt_ms = (time.perf_counter() - t0) * 1000.0
        self._tick_ms = 0.65 * self._tick_ms + 0.35 * max(1.0, dt_ms)

        if self._diag:
            print(f"[mesh-warp] frame={dt_ms:5.1f}ms  zoom={self.zoom:.2f}  "
                  f"preview={self._preview_surface.get_width()}x"
                  f"{self._preview_surface.get_height()}", file=sys.stderr)

    def _get_cached_grid_path(self):
        key = (self._mesh_seq, self._handles_seq, self.cols, self.rows)
        cache = self._mesh_path_cache
        if cache is not None and cache[0] == key:
            return cache[1]

        tmp_surf = cairo.ImageSurface(cairo.FORMAT_A8, 1, 1)
        tmp_cr = cairo.Context(tmp_surf)
        cols, rows = self.cols, self.rows
        g = self.grid
        h = self.handles
        curved = (self.mode == self.MODE_GRID and self._handles_info()[0])

        def _t(i, d):
            """Tangent offset (hx, hy) of vertex ``i`` in direction ``d``."""
            b = 8 * i + 2 * d
            return h[b], h[b + 1]

        def _edge(i0, i1, d0, d1):
            """Mesh edge from vertex ``i0`` to ``i1``. With tangent handles
            it follows the cubic Bezier whose control points are
            ``p0 + (p1-p0)/3 + t0`` and ``p1 - (p1-p0)/3 + t1`` (matching
            :func:`bezier_edge`); without them it is the straight chord."""
            x0, y0 = g[2 * i0], g[2 * i0 + 1]
            x1, y1 = g[2 * i1], g[2 * i1 + 1]
            if not curved:
                tmp_cr.line_to(x1, y1)
                return
            dx, dy = (x1 - x0) / 3.0, (y1 - y0) / 3.0
            hx0, hy0 = _t(i0, d0)
            hx1, hy1 = _t(i1, d1)
            tmp_cr.curve_to(x0 + dx + hx0, y0 + dy + hy0,
                            x1 - dx + hx1, y1 - dy + hy1, x1, y1)

        for r in range(rows + 1):
            base = r * (cols + 1)
            tmp_cr.move_to(g[2 * base], g[2 * base + 1])
            for c in range(1, cols + 1):
                # top edge: Right(v00) -> Left(v10)
                _edge(base + c - 1, base + c, HANDLE_R, HANDLE_L)

        for c in range(cols + 1):
            tmp_cr.move_to(g[2 * c], g[2 * c + 1])
            for r in range(1, rows + 1):
                # left/right edge: Down(v00) -> Up(v01)
                _edge((r - 1) * (cols + 1) + c, r * (cols + 1) + c,
                      HANDLE_D, HANDLE_U)

        path = tmp_cr.copy_path()
        tmp_surf.finish()
        self._mesh_path_cache = (key, path)
        return path

    def draw_mesh_overlay(self, cr, fast=False):
        line_w = max(1.0, 1.2 / self.zoom)
        cr.save()
        cr.translate(self.pad_left, self.pad_top)
        alpha = 0.25 if self.mode == self.MODE_PUPPET else 0.9

        grid_path = self._get_cached_grid_path()

        if not fast:
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.55)
            cr.set_line_width(line_w * 2.4)
            cr.new_path()
            cr.append_path(grid_path)
            cr.stroke()

        cr.set_source_rgba(0.1, 0.85, 1.0, alpha)
        cr.set_line_width(line_w)
        cr.new_path()
        cr.append_path(grid_path)
        cr.stroke()

        has_h, touched = self._handles_info()
        if (self.mode == self.MODE_GRID and
                (has_h or self.selected_indices
                 or self.active_index is not None)):
            self._draw_handles(cr, fast=fast)

        if self.split_mode:
            self._draw_split_preview(cr)

        if (self.mode == self.MODE_GRID and self.use_falloff and
                (self.active_index is not None or self.hovered_index is not None)):
            ci = self.active_index if self.active_index is not None else self.hovered_index
            cx, cy = self.grid[2 * ci], self.grid[2 * ci + 1]
            cr.save()
            cr.set_source_rgba(1.0, 0.8, 0.1, 0.3)
            cr.set_line_width(max(1.0, 1.5 / self.zoom))
            cr.set_dash([4.0 / self.zoom, 4.0 / self.zoom])
            cr.arc(cx, cy, self.falloff_radius, 0, 2 * math.pi)
            cr.stroke()
            cr.restore()

        if self.mode == self.MODE_GRID:
            radius = max(3.5, 5.0 / self.zoom)
            if fast:
                if self.active_index is not None:
                    gx, gy = self.grid[2 * self.active_index], self.grid[2 * self.active_index + 1]
                    cr.set_source_rgba(0.0, 0.0, 0.0, 0.75)
                    cr.arc(gx, gy, radius + 1.5 / self.zoom, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgb(0.2, 1.0, 0.3)
                    cr.arc(gx, gy, radius, 0, 2 * math.pi)
                    cr.fill()
            else:
                for i in range(self._nv()):
                    gx, gy = self.grid[2 * i], self.grid[2 * i + 1]
                    is_sel = i in self.selected_indices
                    is_act = (i == self.active_index)
                    is_hov = (i == self.hovered_index)
                    is_bnd = self.is_boundary_vertex(i)
                    cr.set_source_rgba(0.0, 0.0, 0.0, 0.75)
                    cr.arc(gx, gy, radius + 1.5 / self.zoom, 0, 2 * math.pi)
                    cr.fill()
                    if is_act:      cr.set_source_rgb(0.2, 1.0, 0.3)
                    elif is_sel:    cr.set_source_rgb(1.0, 0.7, 0.0)
                    elif is_hov:    cr.set_source_rgb(0.2, 0.9, 1.0)
                    elif is_bnd and self.lock_boundary:
                                    cr.set_source_rgb(0.5, 0.5, 0.5)
                    else:           cr.set_source_rgb(1.0, 1.0, 1.0)
                    cr.arc(gx, gy, radius, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgba(0.0, 0.0, 0.0, 0.7)
                    cr.arc(gx, gy, radius * 0.35, 0, 2 * math.pi)
                    cr.fill()
        cr.restore()

    def _draw_handles(self, cr, fast=False):
        g = self.grid
        h = self.handles
        r = max(2.5, 4.0 / self.zoom)
        sel = self.selected_indices
        if fast:
            # Drag frames: only vertices that can possibly show something.
            keep = set(self._handles_info()[1])
            if self.active_index is not None:
                keep.add(self.active_index)
            verts = sorted(set(sel) | keep)
        else:
            verts = range(len(g) // 2)
        for i in verts:
            active_dir = (self.active_handle_dir
                          if i == self.active_index else None)
            show_all = (i in sel or i == self.active_index)
            vertex_touched = any(abs(h[8 * i + 2 * d]) > 1e-9 or
                                 abs(h[8 * i + 2 * d + 1]) > 1e-9
                                 for d in range(4))
            for d in range(4):
                pos = self._handle_world_pos(i, d)
                if pos is None:
                    continue          # no adjacent edge in this direction
                hx, hy = pos
                b = 8 * i + 2 * d
                active = (d == active_dir)
                nonzero = abs(h[b]) > 1e-9 or abs(h[b + 1]) > 1e-9
                if nonzero:
                    cr.save()
                    cr.set_source_rgba(1.0, 0.7, 0.0, 0.9)
                    cr.set_line_width(max(1.0, 1.0 / self.zoom))
                    cr.set_dash([3.0 / self.zoom, 3.0 / self.zoom])
                    cr.move_to(g[2 * i], g[2 * i + 1])
                    cr.line_to(hx, hy)
                    cr.stroke()
                    cr.restore()
                # Draw dots only for the selected / active vertex or a
                # vertex that actually has a warped (nonzero) handle.
                if show_all or vertex_touched:
                    cr.set_source_rgba(0.0, 0.0, 0.0, 0.75)
                    cr.arc(hx, hy, r + 1.2 / self.zoom, 0, 2 * math.pi)
                    cr.fill()
                    if active: cr.set_source_rgb(0.2, 1.0, 0.3)
                    else:      cr.set_source_rgb(1.0, 0.85, 0.2)
                    cr.arc(hx, hy, r, 0, 2 * math.pi)
                    cr.fill()

    def draw_puppet_pins(self, cr):
        cr.save()
        cr.translate(self.pad_left, self.pad_top)
        pin_radius = max(5.0, 8.0 / self.zoom)
        inner = pin_radius * 0.45
        for i, pin in enumerate(self.pins):
            dx, dy = pin.dx, pin.dy
            sx, sy = pin.sx, pin.sy
            if abs(dx - sx) > 0.5 or abs(dy - sy) > 0.5:
                cr.save()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.35)
                cr.set_line_width(max(1.0, 1.2 / self.zoom))
                cr.set_dash([4.0 / self.zoom, 4.0 / self.zoom])
                cr.move_to(sx, sy); cr.line_to(dx, dy); cr.stroke()
                cr.restore()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.35)
                cr.arc(sx, sy, pin_radius * 0.4, 0, 2 * math.pi); cr.fill()

            cr.set_source_rgba(0.0, 0.0, 0.0, 0.85)
            cr.arc(dx, dy, pin_radius + 1.5 / self.zoom, 0, 2 * math.pi)
            cr.fill()

            if i == self.active_pin_index:    cr.set_source_rgb(0.2, 1.0, 0.3)
            elif i == self.hovered_pin_index: cr.set_source_rgb(0.2, 0.9, 1.0)
            else:                             cr.set_source_rgb(1.0, 0.9, 0.2)
            cr.arc(dx, dy, pin_radius, 0, 2 * math.pi); cr.fill()

            cr.set_source_rgba(0.0, 0.0, 0.0, 0.85)
            cr.set_line_width(max(1.0, 1.2 / self.zoom))
            cr.move_to(dx - inner, dy); cr.line_to(dx + inner, dy)
            cr.move_to(dx, dy - inner); cr.line_to(dx, dy + inner)
            cr.stroke()

            cr.set_source_rgba(0.0, 0.0, 0.0, 0.7)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(max(9.0, 11.0 / self.zoom))
            cr.move_to(dx + pin_radius * 1.3, dy - pin_radius * 0.8)
            cr.show_text(str(i + 1))
        cr.restore()

    def draw_marquee_box(self, cr):
        sx0, sy0 = self.world_to_screen(self.box_start[0] + self.pad_left,
                                        self.box_start[1] + self.pad_top)
        sx1, sy1 = self.world_to_screen(self.box_current[0] + self.pad_left,
                                        self.box_current[1] + self.pad_top)
        x, y = min(sx0, sx1), min(sy0, sy1)
        w, h = abs(sx1 - sx0), abs(sy1 - sy0)
        cr.save()
        cr.set_source_rgba(0.1, 0.6, 1.0, 0.2)
        cr.rectangle(x, y, w, h); cr.fill()
        cr.set_source_rgba(0.1, 0.8, 1.0, 0.9)
        cr.set_line_width(1.0); cr.set_dash([4.0, 3.0])
        cr.rectangle(x, y, w, h); cr.stroke()
        cr.restore()

    # ==================================================================
    # Apply
    # ==================================================================

    def apply_warp_to_drawable(self):
        self.image.undo_group_start()
        try:
            try:
                if hasattr(self.drawable, "has_alpha") and not self.drawable.has_alpha():
                    self.drawable.add_alpha()
            except Exception:
                pass

            grid, cols, rows, xs, ys, _orig = self._effective_mesh()
            gxs = grid[0::2]
            gys = grid[1::2]
            gmin_x, gmax_x = float(min(gxs)), float(max(gxs))
            gmin_y, gmax_y = float(min(gys)), float(max(gys))

            pad_left, pad_top = self.pad_left, self.pad_top
            cur_w = self.drawable.get_width()
            cur_h = self.drawable.get_height()

            if self.expand_layer:
                wl = max(0, int(math.ceil(-gmin_x)))
                wt = max(0, int(math.ceil(-gmin_y)))
                wr = max(0, int(math.ceil(gmax_x - self.width)))
                wb = max(0, int(math.ceil(gmax_y - self.height)))

                cur_r = max(0, cur_w - self.width - pad_left)
                cur_b = max(0, cur_h - self.height - pad_top)

                add_l = max(0, wl - pad_left)
                add_t = max(0, wt - pad_top)
                add_r = max(0, wr - cur_r)
                add_b = max(0, wb - cur_b)

                if add_l or add_t or add_r or add_b:
                    self.drawable.resize(cur_w + add_l + add_r,
                                         cur_h + add_t + add_b,
                                         add_l, add_t)
                    pad_left += add_l
                    pad_top  += add_t
                    self.pad_left, self.pad_top = pad_left, pad_top

            cur_w = self.drawable.get_width()
            cur_h = self.drawable.get_height()

            padded = [[gxs[i] + pad_left, gys[i] + pad_top] for i in range(len(gxs))]
            grid_json = json.dumps(padded)
            mode_str = "puppet" if self.mode == self.MODE_PUPPET else "grid"
            pins_json = json.dumps([p.to_list() for p in self.pins])

            xs_json = "" if axis_is_uniform(xs, self.width) else \
                json.dumps([round(float(v), 6) for v in xs])
            ys_json = "" if axis_is_uniform(ys, self.height) else \
                json.dumps([round(float(v), 6) for v in ys])

            kw = {
                "xs-json": xs_json, "ys-json": ys_json,
                "cols": cols, "rows": rows,
                "grid-json": grid_json,
                "pad-left": pad_left, "pad-top": pad_top,
                "orig-width": self.orig_width, "orig-height": self.orig_height,
                "pins-json": pins_json, "mode": mode_str,
            }

            if self.existing_mesh_warp_filter is not None:
                try:
                    cfg = self.existing_mesh_warp_filter.get_config()
                    for k, v in kw.items():
                        cfg.set_property(k, v)
                    self.existing_mesh_warp_filter.update()
                except Exception as e:
                    Gimp.message(f"Mesh Warp: could not update filter ({e}); recreating.")
                    self.existing_mesh_warp_filter = None

            if self.existing_mesh_warp_filter is None:
                filt = Gimp.DrawableFilter.new(self.drawable, GEGL_OP_NAME, GEGL_OP_LABEL)
                cfg = filt.get_config()
                for k, v in kw.items():
                    cfg.set_property(k, v)
                self.drawable.append_filter(filt)
                self.existing_mesh_warp_filter = filt

            self.drawable.update(0, 0, cur_w, cur_h)
        finally:
            self.image.undo_group_end()
            Gimp.displays_flush()


# ==============================================================================
# Plugin entry
# ==============================================================================

class MeshWarpPlugin(Gimp.PlugIn):
    def do_set_i18n(self, procname):
        return True, 'gimp30-python', None

    def do_query_procedures(self):
        procs = [PLUG_IN_PROC]
        if _watch_enabled():
            procs.append(WATCH_PROC)
        return procs

    def do_init_procedures(self):
        return [WATCH_PROC] if _watch_enabled() else []

    # Background procedure: re-opens the Python window when the GEGL options
    # dialog of the Mesh Warp filter is opened from the layer's fx list
    # (see the watcher block in mesh-warp.c).
    def watch_run(self, procedure, config, data):
        try:
            procedure.persistent_ready()
            self.persistent_enable()
        except Exception as e:
            print(f"[mesh-warp] watcher init failed: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        state = {"busy": False, "retries": 0}

        def fire():
            _mwlog("watcher: trigger event")
            if state["busy"]:
                # An editor session is already running: consume the trigger
                # and ack at once so the hidden GEGL dialog is just closed.
                try:
                    os.unlink(WATCH_TRIGGER)
                except OSError:
                    pass
                _WATCH_PENDING[0] = True
                _watch_ack()
                return
            hint = _read_watch_hint()
            try:
                os.unlink(WATCH_TRIGGER)
            except FileNotFoundError:
                return
            except Exception:
                # Windows: the C side may still hold the file open for a
                # moment. Retry shortly instead of losing the trigger.
                if state["retries"] < 40:
                    state["retries"] += 1
                    GLib.timeout_add(25, lambda: (fire(), False)[1])
                return
            state["retries"] = 0

            _WATCH_PENDING[0] = True
            _watch_claim()
            target = _find_watch_target(hint)
            _mwlog("watcher: target found" if target else "watcher: no target")
            if target is None:
                _watch_ack()
                return

            img, drw = target
            try:
                _mwlog(f"watcher: chosen image id={img.get_id()} name={img.get_name()!r} layer id={drw.get_id()}")
            except Exception:
                pass
            state["busy"] = True
            try:
                # Run the editor in this (persistent) process.
                self._watch_mode = True
                self.run(procedure, Gimp.RunMode.INTERACTIVE,
                         img, [drw], None, None)
            except Exception:
                traceback.print_exc()
            finally:
                self._watch_mode = False
                state["busy"] = False
                _watch_ack()  # no-op if already sent on first draw
                target = img = drw = None
                # persistent process: give memory back after each session
                try:
                    import gc
                    gc.collect()
                    if sys.platform.startswith("linux"):
                        ctypes.CDLL("libc.so.6").malloc_trim(0)
                except Exception:
                    pass

        def on_event(_mon, gfile, other, event):
            # g_file_set_contents() writes a temp file then renames it, so the
            # trigger can arrive as CREATED, MOVED_IN or RENAMED (target is
            # `other`). Accept any event that involves the trigger name.
            names = {f.get_basename() for f in (gfile, other) if f is not None}
            if "mesh-warp-trigger" not in names:
                return
            if event in (Gio.FileMonitorEvent.CREATED,
                         Gio.FileMonitorEvent.CHANGES_DONE_HINT,
                         Gio.FileMonitorEvent.CHANGED,
                         Gio.FileMonitorEvent.RENAMED,
                         Gio.FileMonitorEvent.MOVED_IN):
                GLib.idle_add(lambda: (fire(), False)[1],
                              priority=GLib.PRIORITY_HIGH)

        # Pre-load GTK once shortly after startup so the first editor open
        # does not pay for it. MW_WATCH_PREWARM=0 skips this.
        def _prewarm():
            try:
                GimpUi.init(PLUG_IN_BINARY)
                _mwlog("watcher: prewarmed")
            except Exception:
                traceback.print_exc()
            return False

        if os.environ.get("MW_WATCH_PREWARM", "1") != "0":
            GLib.timeout_add_seconds(3, _prewarm)

        # Event driven (inotify / ReadDirectoryChanges): zero wakeups while
        # idle. Falls back to a slow poll only if the monitor cannot be made.
        try:
            monitor = Gio.File.new_for_path(
                os.path.dirname(WATCH_TRIGGER)
            ).monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
            monitor.connect("changed", on_event)
            self._watch_monitor = monitor  # keep alive
            try:
                os.unlink(WATCH_TRIGGER)  # drop stale trigger from a crashed run
            except OSError:
                pass
        except Exception as e:
            print(f"[mesh-warp] file monitor unavailable ({e}); polling")
            GLib.timeout_add(
                500,
                lambda: (os.path.exists(WATCH_TRIGGER) and fire(), True)[1])

        GLib.MainLoop().run()
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

    def do_create_procedure(self, name):
        if name == WATCH_PROC:
            proc = Gimp.Procedure.new(
                self, name, Gimp.PDBProcType.PERSISTENT, self.watch_run, None)
            proc.set_documentation(
                "Mesh Warp background watcher",
                "Re-opens the Mesh Warp window when the GEGL options dialog "
                "of the Mesh Warp filter is opened from the layer's fx list.",
                name)
            proc.set_attribution("Hex", "Hex", "2026")
            return proc
        if name != PLUG_IN_PROC:
            return None
        p = Gimp.ImageProcedure.new(self, name, Gimp.PDBProcType.PLUGIN, self.run, None)
        p.set_image_types("RGB*, GRAY*, INDEXED*")
        p.set_sensitivity_mask(
            Gimp.ProcedureSensitivityMask.DRAWABLE |
            Gimp.ProcedureSensitivityMask.DRAWABLES)
        p.set_menu_label("_Mesh Warp...")
        p.add_menu_path("<Image>/Filters/Deform")
        p.add_menu_path("<Image>/Tools/Transform Tools")
        p.set_attribution("Hex", "Hex", "2026")
        p.set_documentation(
            "Interactive Mesh Warp with Presets & Puppet Pins",
            "Interactively deform layers using a mesh-warp grid or puppet pins. "
            "Warp math runs in C with OpenMP; Python handles only the UI.",
            PLUG_IN_PROC)
        return p

    def run(self, procedure, run_mode, image, drawables, config, data):
        if run_mode == Gimp.RunMode.NONINTERACTIVE:
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        if len(drawables) != 1 or not isinstance(drawables[0], Gimp.Drawable):
            Gimp.message("Mesh Warp requires exactly one active layer.")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        if _core is None:
            Gimp.message("Mesh Warp: native core unavailable.\n%s" % _CORE_ERROR)
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        try:
            GimpUi.init(PLUG_IN_BINARY)
        except Exception as e:
            traceback.print_exc()
            Gimp.message(f"Mesh Warp UI init error: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        try:
            _mwlog("dialog: constructing")
            dlg = MeshWarpDialog(image, drawables[0])
            _mwlog("dialog: constructed")
        except Exception as e:
            traceback.print_exc()
            Gimp.message(f"Mesh Warp Error:\n{e}\n\n{traceback.format_exc()}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        # Watcher mode: the process started with GIMP, so the parent-window
        # handle is stale; on Wayland setting it is a fatal protocol error.
        if not getattr(self, "_watch_mode", False):
            GimpUi.window_set_transient(dlg)
        _mwlog("dialog: run()")
        resp = dlg.run()
        _mwlog("dialog: closed")
        if resp == Gtk.ResponseType.OK:
            try:
                dlg.apply_warp_to_drawable()
            except Exception as e:
                traceback.print_exc()
                Gimp.message(f"Mesh Warp Apply Error: {e}")
            dlg.destroy()
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)
        dlg.destroy()
        return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)


if __name__ == '__main__':
    Gimp.main(MeshWarpPlugin.__gtype__, sys.argv)
