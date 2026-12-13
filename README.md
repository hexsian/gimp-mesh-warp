# GIMP 3.2+ Mesh Warp & Transform Presets Plugin

### Download code and binaries for the latest version here

https://github.com/hexsian/gimp-mesh-warp/releases

Demo: 



https://github.com/user-attachments/assets/8ab8e44b-5e2f-4673-9d15-a96c6f7877ff



---

### NEWS

This is a fork of [bunnywaffle/gimp-mesh-warp](https://github.com/bunnywaffle/gimp-mesh-warp) with major additions: Non-Destructive Editing (NDE) through GIMP 3.2's `Gimp.DrawableFilter` API, **Split Warp** (grid lines anywhere, T-junctions), **Bezier handles** on every vertex, a Puppet Pins mode with windowed Gaussian RBF in C, saveable mesh presets, reference-layer preview, undo/redo, **click-the-filter-in-the-fx-list re-editing**, performance fixes, and a rewritten C GEGL operation that supports caching, GMutex thread safety, tight output bounds and tight per-chunk source reads.

Requires GIMP 3.2 or newer. The NDE workflow depends on `Gimp.DrawableFilter`, which was stabilised in GIMP 3.2. Older 3.0.x builds may work in a semi-destructive mode but the layer-effects UI will not show the filter.

Binaries are provided for Linux and Windows. macOS users must compile the GEGL operation from source. Building on Windows with MSYS2 has been tested; macOS is untested but should work with Homebrew dependencies.

---

### Third party GEGL GIMP Plugin — Mesh Warp

This is a third-party GEGL filter plugin for GIMP 3.2+, packaged as two pieces:

* A C GEGL operation, `custom:mesh-warp`, which performs the actual backward pixel remap (bilinear sampling with a per-pixel inverse solve) and also exports the fast-preview / mesh-math functions used by the dialog through `ctypes` (preview renderer, RBF, grid resampling, Laplacian smoothing, Coons-patch tessellation). The same library optionally contains the *filter-dialog watcher* (see [Re-editing from the fx list](#re-editing-from-the-fx-list)).
* A Python plugin that provides the interactive dialog, canvas, grid editing and puppet pins. Python only handles UI, state and events; no NumPy is needed.

Unlike most chained-node GEGL plugins, this one contains its own pixel math. That is what allows it to run as a real non-destructive layer effect instead of a bake-and-done filter.

Everything is open source, GPL-3.0 licensed, and the original upstream work is credited below.

---

## What this plugin does

### Warping modes
* **Grid mode** — drag mesh vertices directly. Shift+click multi-select, marquee select, optional cosine falloff for soft drags.
* **Puppet mode** — click to place pins, drag to deform locally; multiple pins blend through a native Gaussian RBF. Adjustable Pin Radius. Split Warp lines stay usable in Puppet mode.
* **15 Photoshop-style Warp presets** — Arc, Arc Lower, Arc Upper, Arch, Bulge, Shell Lower, Shell Upper, Flag, Wave, Fish, Rise, FishEye, Inflate, Squeeze, Twist, plus **Custom** for free-form dragging. Bend / H-Distort / V-Distort sliders and a Vertical orientation toggle.

### Mesh editing
* **Split Warp** — insert grid lines anywhere instead of only at even spacing. Modes: `| Vertical`, `— Horizontal`, `+ Both`. Hover previews the new line (yellow dashed). Shift+click adds a *partial* line (a T-junction spanning one cell), Ctrl+click deletes the nearest line (shown in red), Esc leaves the mode. Inserted lines never change the current warp. **Even Spacing** redistributes lines evenly while keeping the warp approximately.
* **Bezier handles** — hold **Alt** and drag a vertex's tangent grip to curve the mesh edges (Coons patches, tessellated in C). Grip coupling: `symmetric` (opposite grip mirrors), `smooth` (keeps its own length), `independent`; press **M** to cycle. The **Split Handles** toggle (or holding Shift while grabbing) moves one grip alone. Shift while dragging constrains to the 8 compass rays.
* **Distribute** — with 3+ vertices selected, **Dist X** / **Dist Y** (or **D** / **V**) space the selection evenly; endpoints stay fixed.
* **Nudge** — arrow keys move the selected vertices by 1 px (**Shift** = 10 px, **Ctrl** = 0.1 px).
* **Uniform scale** — **Alt + `+`** / **Alt + `-`** scales the whole mesh about its centre (×1.2 / ×0.8); handles scale with it.
* **Symmetry** — mirror L/R or T/B for vertices, handles and pins (when the grid lines are themselves symmetric).
* **Lock Edges** — keep the outer boundary fixed.
* **Smooth** — one-click Laplacian relaxation (spacing-aware for non-uniform meshes).
* **Cols / Rows** spinners (2–48 lines). Right-click a vertex, or press Delete/Backspace on a selection, to reset those vertices.
* **Reset** restores the original mesh and clears pins and handles.

### Presets you can save
* **Save… / Load…** write and read the whole mesh (grid, split lines, handles, pins, mode) as a resolution-independent JSON file, so a preset made on one image can be applied to another size. Default folder: `~/.local/share/mesh-warp/presets` (platform equivalent of GLib's user data dir). Load is undoable.

### Preview & navigation
* **Interactive canvas** with the warp rendered in C (OpenMP when available) at a bounded preview resolution, so huge layers stay responsive.
* **Show Grid** (H), **Ghost Original** (faint un-warped image), checkerboard background.
* **Opacity** slider fades the warped layer so reference layers show through.
* **Above / Below reference layers** — `Off`, `Nearest` (closest visible layer) or `Composite` (all visible layers on that side) are drawn un-warped around the warped layer, so you can line a warp up against neighbouring artwork.
* **Fit**, **100%**, zoom label, **Maximize / Restore** button (the view auto-fits when the window is maximised or restored).
* **Undo / Redo** (up to 64 steps) for every mesh edit, split, preset load and pin action.

### Non-destructive & safe
* **Non-Destructive Editing** — the warp is a GIMP 3.2 layer effect. Re-open it at any time to change the grid, handles, pins or preset. Pixels are never baked.
* **Auto-Expand** — artwork that warps past the original boundaries is preserved, never clipped.
* **Seam-free output** — final layer commits use continuous backward remapping with sub-pixel bilinear interpolation. No grid, no wireframe, no zigzag seams.
* **Fast on big layers** — the GEGL op only reads, per render chunk, the part of the source that chunk actually needs (not the whole mesh cell), which matters a lot on large images with a coarse grid.

One caveat about Puppet mode: it uses a Gaussian RBF, not ARAP (As-Rigid-As-Possible). It is excellent for localised warps on face, hair, fabric, and contours, but it cannot rotate limbs around a joint the way Photoshop's Puppet Warp does. If you need genuine pose changes, this plugin will not replace Photoshop Puppet Warp.

---

## Controls

| Action | Input |
|---|---|
| Move vertex / selection | Drag a vertex (Shift while pressing = constrain to 8 directions) |
| Multi-select | Shift+click, or drag a marquee on empty canvas |
| Reset vertex | Right-click a vertex, or select + Delete/Backspace |
| Bezier handle | **Alt**+drag a grip (Shift while grabbing = move one grip alone) |
| Cycle handle coupling | **M** |
| Add pin (Puppet) | Click empty canvas (Shift+click = add without dragging) |
| Delete pin (Puppet) | Right-click the pin, or select + Delete |
| Pan | Wheel = vertical, **Shift+wheel** = horizontal, Space+drag or middle-drag, two-finger swipe |
| Zoom | **Ctrl+wheel**, `+` / `-`, `0` = fit |
| Nudge | Arrow keys (Shift 10 px, Ctrl 0.1 px) |
| Scale whole mesh | Alt + `+` / Alt + `-` |
| Distribute selection | **D** (X) / **V** (Y), needs 3+ selected |
| Toggle grid | **H** |
| Undo / Redo | Ctrl+Z / Ctrl+Shift+Z or Ctrl+Y |
| Split Warp | Pick a split mode, click to insert; Shift+click partial; Ctrl+click delete; Esc exit |

---

## Re-editing from the fx list

GIMP does not let a plug-in provide its own dialog for a GEGL filter, so clicking *Mesh Warp* in a layer's fx (layer effects) list normally opens GIMP's generic options dialog. This project works around that:

* the GEGL library (built with `-DMW_HAVE_GTK`) hooks the moment GIMP maps a dialog titled "Mesh Warp", hides it at once (no flash) and drops a trigger file in the temp folder;
* the trigger file also carries the title of the image window the dialog belongs to; a small persistent background plug-in, `plug-in-mesh-warp-watcher`, picks it up through a file monitor (no polling), works out which image and layer you clicked (see below) and opens the real Mesh Warp window for it;
* when the window has drawn its first frame the hidden GIMP dialog is closed. While the editor is being built the C side waits up to 2 minutes (huge layers); if no editor ever answers, it gives up after 4 seconds.

**Which image and layer opens.** Several images (tabs) and several layers with a Mesh Warp filter can coexist, and clicking the filter always opens the right one:

* the image is identified from the title of the window the generic dialog belongs to (it contains `<image name>-<image id>.<n>`), so it is the image in the tab you clicked in, not the first image that has the filter;
* the layer is the one GIMP itself is editing: GIMP adds a fresh preview filter to that layer, so it is the layer owning the newest Mesh Warp filter (with two or more on it). You do **not** need to select the layer first; clicking the `fx` entry of an unselected layer works;
* if either lookup fails, the plug-in falls back to the selected layer that carries the filter, then to any layer with the filter in that image.

Notes:

* It runs inside GIMP's main process and relies on the GTK 3 widget internals of GIMP 3.2, so a future GIMP update may break it. It is on by default and can be turned off (see below); *Filters → Deform → Mesh Warp...* always works regardless.
* Without `-DMW_HAVE_GTK` the library builds fine and the plugin works exactly as before; only this fx-click shortcut is missing.
* Tested on Linux (GIMPhoto/GIMP 3.2, Wayland), including several open images and several filtered layers. The Windows build follows the same approach as the Puppet Warp plug-in's watcher, which is verified on Windows, but is not verified for Mesh Warp itself.
* Update `mesh-warp.so`/`.dll` and `mesh-warp.py` together. With an old library and a new `.py`, the plug-in still works but cannot tell which image you clicked and uses the older selected-layer logic.
* After installing or updating, **restart GIMP** so the background procedure is registered.

### Environment variables

| Variable | Effect |
|---|---|
| `MW_WATCH=0` | Disable the watcher (C and Python). `MW_WATCH=2` = dry run: only logs, never closes the dialog. |
| `MW_DEBUG=1` | Timestamped `[mw-watch]` / `[mw-py]` log lines (run GIMP from a terminal), including `target: image matched=...` and `target: editing layer id=...` |
| `MW_WATCH_PREWARM=0` | Skip pre-loading GTK shortly after startup (saves a little memory until first use) |
| `MESH_WARP_DIAG=1` | Per-frame render timing in the dialog |

---

## Windows Installation

The `.dll` and `.py` files can either be placed together or in their respective system folders.

### Separate GEGL folder
The Python plugin lives here:

`C:\Users\USERNAME\AppData\Roaming\GIMP\3.2\plug-ins\mesh-warp\mesh-warp.py`

And the GEGL operation `.dll` lives here:

`C:\Users\USERNAME\AppData\Local\gegl-0.4\plug-ins\mesh-warp.dll`

### Usage:
1. Restart GIMP.
2. **Open or create an image with an active layer** (the plugin requires an active drawable to appear).
3. The plugin will be available under:
   * **Filters → Deform → Mesh Warp...**
   * or **Tools → Transform Tools → Mesh Warp...**
4. After applying, click **Mesh Warp** in the layer's fx list to re-edit it (see [Re-editing from the fx list](#re-editing-from-the-fx-list)).

For Windows portable apps, place `mesh-warp.dll` inside the `gegl-0.4\plug-ins\` folder of your GIMPPortable installation, and place `mesh-warp.py` inside `...\GIMPPortable\App\gimp\share\gimp\3.2\plug-ins\mesh-warp\`.

---

## Linux

The `.so` and `.py` files go in separate places.

The Python plugin goes here, and you may need to create the folder:

`~/.config/GIMP/3.2/plug-ins/mesh-warp/mesh-warp.py`

The GEGL operation goes here:

`~/.local/share/gegl-0.4/plug-ins/mesh-warp.so`

Then restart GIMP and open **Filters → Deform → Mesh Warp...** (or **Tools → Transform Tools → Mesh Warp...**).

Precompiled `.so` binaries are attached to GitHub releases. If you use a release binary, skip compilation and copy the `.so` directly.

For Flatpak Linux (including Chromebook GIMP as Flatpak), put the `.so` here:

`~/.var/app/org.gimp.GIMP/data/gegl-0.4/plug-ins/mesh-warp.so`

The Python plugin remains at `~/.config/GIMP/3.2/plug-ins/mesh-warp/mesh-warp.py`. (The fx-click watcher has not been tested inside Flatpak/Snap sandboxes.)

For Snap Linux:

`~/snap/gimp/COMMON_REVISION/.local/share/gegl-0.4/plug-ins/mesh-warp.so`

---

## macOS (untested, no precompiled binaries)

`.dylib` files for GEGL go here:

`~/Library/Application Support/GEGL/0.4/plug-ins/mesh-warp.dylib`

The Python plugin goes here:

`~/Library/Application Support/GIMP/3.2/plug-ins/mesh-warp/mesh-warp.py`

To compile on macOS via Homebrew:

```bash
brew install pkg-config glib gegl
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -fPIC \
    -I. mesh-warp.c -o mesh-warp.dylib -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0)
```

(This builds without the fx-click watcher. To include it, also `brew install gtk+3` and add `-DMW_HAVE_GTK` and `gtk+-3.0` to the pkg-config list — untested on macOS.)

After copying the file into the GEGL folder, Gatekeeper may block it. Run:

```bash
cd ~/Library/Application\ Support/GEGL/0.4/plug-ins/
sudo xattr -rd com.apple.quarantine *.dylib
```

> **Note for Linux / macOS**: Ensure the Python script is executable:
> ```bash
> chmod +x mesh-warp/mesh-warp.py
> ```

---

## How to compile

Build dependencies vary by platform: C compiler, `pkg-config`, GLib development headers, GEGL development headers, and — for the fx-click watcher — GTK 3 development headers.

* **Debian / Ubuntu**: `sudo apt install build-essential pkg-config libglib2.0-dev libgegl-dev libgtk-3-dev`
* **Arch Linux**: `sudo pacman -S base-devel pkg-config glib2 gegl gtk3`
* **Fedora**: `sudo dnf install gcc pkg-config glib2-devel gegl-devel gtk3-devel`
* **Windows (MSYS2 UCRT64 / MINGW64)**: `pacman -S mingw-w64-ucrt-x86_64-toolchain pkg-config mingw-w64-ucrt-x86_64-glib2 mingw-w64-ucrt-x86_64-gegl mingw-w64-ucrt-x86_64-gtk3`

### Build command for Linux (with the fx-click watcher):

```bash
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -fPIC -fopenmp \
    -DMW_HAVE_GTK -Wl,-z,nodelete \
    -I. mesh-warp.c -o mesh-warp.so -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
```

`-Wl,-z,nodelete` keeps the library mapped so the watcher hook can never point into unloaded code.

Without the watcher (no GTK needed), drop `-DMW_HAVE_GTK`, `-Wl,-z,nodelete` and `gtk+-3.0`.

### Build command for Windows (MSYS2, with the fx-click watcher):

> **Important**: On Windows, you must pass `-Wl,--export-all-symbols` so that Python `ctypes` can access the preview rendering functions. Drop `-fopenmp` to prevent external dependencies like `libgomp-1.dll`:

```bash
gcc -O3 -shared -Wl,--export-all-symbols -DMW_HAVE_GTK -I. mesh-warp.c -o mesh-warp.dll \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
```

The Windows build pins the DLL in memory itself, so `-Wl,-z,nodelete` is not used there. Without the watcher, drop `-DMW_HAVE_GTK` and `gtk+-3.0`.

*(If you build with `-fopenmp` for multithreading, you must bundle `libgomp-1.dll` and `libwinpthread-1.dll` alongside `mesh-warp.dll`, otherwise standard Windows GIMP installations will fail to load the library. If GIMP also reports a missing `libgcc_s_seh-1.dll`, add `-static-libgcc`.)*

### macOS / no-GTK build

See the macOS section above.

---

## Frequently Asked Questions

**The plugin does not appear in the menu.**
* **Make sure an image is open:** The plugin uses `Gimp.ProcedureSensitivityMask.DRAWABLE`. If no image or layer is open, GIMP hides or disables the menu item.
* Check the correct menu location: **Filters → Deform → Mesh Warp...** or **Tools → Transform Tools → Mesh Warp...**.
* If GIMP crashed on a previous launch, it may have cached the failed state in `pluginrc`. Delete `pluginrc` inside `AppData\Roaming\GIMP\3.2\` and restart GIMP.

**Clicking Mesh Warp in the fx list still shows GIMP's generic options dialog.**
* The library was built without `-DMW_HAVE_GTK`, or GIMP was not restarted after installing. Run GIMP from a terminal with `MW_DEBUG=1`: you should see `[mw-watch] started, event-driven` at startup, then `dialog mapped` and `closed dialog (acked)` when you click the filter. If `dialog seen: title="..."` shows a different title than "Mesh Warp", please open an issue with that line.
* `MW_WATCH=0` in your environment disables the feature.

**Clicking fx opens Mesh Warp for the wrong image or layer.**
* Make sure `mesh-warp.py` and the compiled library are both the latest version, then restart GIMP. Run GIMP with `MW_DEBUG=1` and look for `target: image matched=True` (image found from the window title) and `target: editing layer id=... (preview filter)` (layer found). If `matched=False`, please open an issue with your window title format.

**The editor takes a few seconds to appear when opened from the fx list on a big image.**
* GIMP renders its own preview of the filter at the same time. The editor is not shown until it has drawn its first frame; the hidden GIMP dialog is closed only afterwards. Opening via *Filters → Deform → Mesh Warp...* skips that extra render.

**Error: `AttributeError: function 'mesh_preview_render' not found`.**
* Your `mesh-warp.dll` was compiled without exported symbol visibility. Rebuild the `.dll` with the `-Wl,--export-all-symbols` flag, or ensure the functions are tagged with `__declspec(dllexport)`.

**Error: `The native core is outdated (ABI ..., need 3)`.**
* The Python plugin and the compiled library are from different versions. Rebuild `mesh-warp.so` / `mesh-warp.dll` from the `mesh-warp.c` that matches your `mesh-warp.py`.

**Error: `Could not find module '...mesh-warp.dll' (or one of its dependencies)`.**
* The DLL was compiled with `-fopenmp`, but the target machine lacks `libgomp-1.dll`. Recompile the DLL without `-fopenmp` (recommended for distribution) or copy `libgomp-1.dll` into the plug-ins directory next to `mesh-warp.dll`.

**Do I need NumPy installed?**
* No. Unlike earlier Python-only implementations, all heavy mathematical lifting (bilinear sampling, Laplacian smoothing, Gaussian RBF for puppet pins, Coons tessellation for handles) is computed directly in the C library via `ctypes`.

**The layer-effects list does not show Mesh Warp.**
* You need GIMP 3.2 or newer. The NDE workflow is built on the `Gimp.DrawableFilter` API, which was not stable in GIMP 3.0.x.

**Can I rotate limbs with Puppet mode like Photoshop Puppet Warp?**
* No. This plugin uses a Gaussian RBF, which translates but does not perform rigid rotation. It is designed for localized deforms (facial expressions, hair, cloth), not full-body character rigging.

---

## Credits and License

* Original plugin by [bunnywaffle](https://github.com/bunnywaffle/gimp-mesh-warp).
* Enhancements & GIMP 3.2+ NDE port by [Hexsian](https://github.com/hexsian/gimp-mesh-warp).

Licensed under GNU GPL v3.0 or later.
