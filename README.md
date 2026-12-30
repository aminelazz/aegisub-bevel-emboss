# aegisub-bevel-emboss

A dual-mode Python desktop **3D Bevel & Emboss Studio** (`bevel_worker.py`) paired with a zero-dependency **Aegisub Automation 4 Lua macro** (`bevel_emboss.lua`) that transforms Arabic (RTL cursive with harakat) and Latin subtitle lines into multi-layered native ASS `\p2` vector signs with full Photoshop-style lighting and contour controls.

## Features

- **Arabic RTL Cursive & Harakat Shaping**: 2x supersampled rendering via Pillow + HarfBuzz/Raqm (`libraqm` + `fribidi`) preserves Arabic cursive connections, ligatures, and diacritics (`harakat`).
- **3D Surface Normal Bevel Engine**: Dual Euclidean distance transforms (`cv2.distanceTransform`), Scharr surface normals, Photoshop-convention light vector `(Angle, Altitude)`, and 6 Gloss Contours (`Linear`, `Gaussian`, `Half Round`, `Cove`, `Ring`, `Cone`).
- **All 4 Photoshop Styles**: `Inner Bevel`, `Outer Bevel`, `Emboss`, and `Pillow Emboss`, with `Smooth (Rounded)` or `Chisel Hard (Sharp Ridge)` techniques and `Up (Raised)` or `Down (Carved / Debossed)` direction.
- **Native Sub-Pixel ASS Output**:
  - `\p2` vector drawings and `\clip(2, ...)` / `\iclip(2, ...)` (0.5 px sub-pixel precision matching the 2x supersampled canvas).
  - Layer stacking offset from the source line's `Layer: N`: `N` = Base Text (+ Outer Bevel underneath when applicable), `N+1` = Shadow Bevel bands, `N+2` = Highlight Bevel bands.
  - Configurable **Tonal Bands** (1–5, default 3), **Contour Precision** (`approxPolyDP`), **X/Y Alignment Nudge**, and toggleable **Native ASS Text** vs **Vectorized Base Layer (`\p2`)**.
  - Inherits `\pos`, `\an`, `\fn`, `\fs`, `\b`, `\i`, `\1c`, `\3c`, `\bord`, `\shad`, `\fscx`/`\fscy`, `\frz`, `\fad`, `\move`, and `\N` breaks (falling back to `[V4+ Styles]`).
  - Automatically omits static screen-space `\clip` when `\move` is used and rotates screen-space `\clip` when `\frz` is set.
- **Dark Photoshop-Inspired Tkinter Studio**:
  - Live preview canvas with toggleable background (`Dark Grid` / `Checkerboard` / active `Video Frame` crop via OpenCV + FFmpeg fallback) and Zoom (`Fit` / `100%` / `200%`).
  - Interactive circular **360° Angle & Altitude Light Dial** synced bidirectionally with numeric entries.
  - Multi-line Aegisub selection support (**Apply to all N selected lines** checkbox).
  - Shared cross-platform config persistence (`aegisub-bevel-emboss.json`).

## Installation

### Option 1: Prebuilt Release (Recommended)

1. Download the archive for your OS from the [Releases](../../releases) page:
   - Windows: `aegisub-bevel-emboss-windows.zip` (`bevel_worker.exe` + `bevel_emboss.lua`)
   - Linux: `aegisub-bevel-emboss-linux.zip` (`bevel_worker` + `bevel_emboss.lua`)
2. Extract the archive to a permanent folder (on Linux, ensure `chmod +x bevel_worker`).
3. Copy `bevel_emboss.lua` into Aegisub's `automation/autoload/` directory and reload Automation scripts.
4. Select a dialogue line in Aegisub, run **Automation → 3D Bevel & Emboss Studio**, click **Browse...** to select `bevel_worker.exe` / `bevel_worker`, and launch!

### Option 2: Run from Source (Python 3.10+)

```bash
pip install -r requirements.txt
python3 bevel_worker.py                 # Standalone Studio
python3 bevel_worker.py --self-test     # Verify Raqm shaping & bevel engine
```

> **Note for Windows source users:** PyPI Pillow wheels include HarfBuzz + a modified Raqm shim that loads `fribidi-0.dll` at runtime. Place `fribidi-0.dll` alongside `python.exe` (or on `PATH`) for full Arabic cursive shaping. The prebuilt GitHub Actions Windows release binary bundles `fribidi-0.dll` automatically.

## CLI Modes

| Command | Description |
|---|---|
| `python3 bevel_worker.py` | Launch Standalone Studio (with `Copy ASS Lines to Clipboard`) |
| `python3 bevel_worker.py --aegisub <payload.json>` | Launch Aegisub-integrated Studio (with `Apply to Aegisub`) |
| `python3 bevel_worker.py --headless <payload.json>` | Run the bevel engine without opening a GUI window |
| `python3 bevel_worker.py --self-test [--report out.json]` | Verify Raqm Arabic shaping, all 4 styles, and ASS syntax |

## Configuration File

Both `bevel_emboss.lua` and `bevel_worker.py` share a single cross-platform JSON config file (merge-saved so Lua's `worker_path` and Python's studio preferences never overwrite each other):

- **Windows:** `%APPDATA%\aegisub\config\aegisub-bevel-emboss.json`
- **Linux / macOS:** `~/.config/aegisub/config/aegisub-bevel-emboss.json`

## License

MIT
