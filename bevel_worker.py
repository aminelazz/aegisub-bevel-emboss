#!/usr/bin/env python3
"""Dual-mode Aegisub 3D Bevel & Emboss Studio (GUI + CLI).

Transforms Arabic (RTL cursive with harakat) and Latin subtitle lines into
multi-layered native ASS \\p2 vector signs with Photoshop-style lighting,
gloss contours, and cross-platform config persistence.

Usage:
    bevel_worker.py                        # Standalone Tkinter Studio
    bevel_worker.py --aegisub <file.json>  # Aegisub-integrated Studio
    bevel_worker.py --headless <file.json> # Headless batch/CLI render
    bevel_worker.py --self-test [--report <file.json>]
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import functools
import hashlib
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Frozen PyInstaller FriBiDi Bootstrap (MUST execute before PIL.ImageFont)
# ---------------------------------------------------------------------------
def _bootstrap_frozen_fribidi() -> None:
    if not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return
    if os.name == "nt":
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(meipass)
            except OSError:
                pass
        current_path = os.environ.get("PATH", "")
        if meipass not in current_path.split(os.pathsep):
            os.environ["PATH"] = meipass + os.pathsep + current_path
    elif sys.platform.startswith("linux"):
        for candidate in ("libfribidi.so.0", "libfribidi.so"):
            so_path = os.path.join(meipass, candidate)
            if os.path.isfile(so_path):
                try:
                    ctypes.CDLL(so_path, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass
                break


_bootstrap_frozen_fribidi()

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, features as pil_features

# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------
SUPERSAMPLE = 2
FAUX_ITALIC_SHEAR = 0.2126  # tan(12°), matching libass/VSFilter synthetic oblique
_GDI_CACHE_DIR = Path(tempfile.gettempdir()) / "aegisub_bevel_gdi_fonts"

STYLES = (
    "Inner Bevel",
    "Outer Bevel",
    "Emboss",
    "Pillow Emboss",
)

TECHNIQUES = (
    "Smooth (Rounded)",
    "Chisel Hard (Sharp Ridge)",
)

DIRECTIONS = (
    "Up (Raised)",
    "Down (Carved / Debossed)",
)

CONTOURS = (
    "Linear",
    "Gaussian",
    "Half Round",
    "Cove",
    "Ring",
    "Cone",
)

PREVIEW_BACKGROUNDS = (
    "Dark Grid",
    "Checkerboard",
    "Video Frame",
)

PREVIEW_ZOOMS = (
    "Fit",
    "100%",
    "200%",
)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "style": "Inner Bevel",
    "technique": "Smooth (Rounded)",
    "direction": "Up (Raised)",
    "size_px": 5,
    "depth_pct": 100,
    "soften": 1.2,
    "angle": 120.0,
    "altitude": 30.0,
    "contour": "Linear",
    "highlight_color": "#FFFFFF",
    "highlight_opacity": 75,
    "shadow_color": "#000000",
    "shadow_opacity": 75,
    "tonal_bands": 3,
    "contour_precision": 1.2,
    "nudge_x": 0.0,
    "nudge_y": 0.0,
    "vectorize_base": False,
    "preview_bg": "Dark Grid",
    "preview_zoom": "Fit",
    "standalone_text": "أهلاً بكم — Bevel 3D",
    "standalone_font": "",
    "standalone_fs": 72,
    "standalone_fill": "#3A86FF",
    "standalone_play_res_x": 1920,
    "standalone_play_res_y": 1080,
    "standalone_bold": True,
    "standalone_italic": False,
    "custom_font_path": "",
}

ARABIC_FALLBACK_FONTS = (
    "Cairo",
    "Amiri",
    "Noto Sans Arabic",
    "Segoe UI",
    "Tahoma",
    "Arial",
    "DejaVu Sans",
    "FreeSans",
    "Liberation Sans",
)


def raqm_available() -> bool:
    try:
        return bool(pil_features.check("raqm"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Cross-Platform JSON Config Persistence
# ---------------------------------------------------------------------------
def get_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or str(Path.home()))
        return base / "aegisub" / "config" / "aegisub-bevel-emboss.json"
    return Path.home() / ".config" / "aegisub" / "config" / "aegisub-bevel-emboss.json"


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    cfg_path = Path(path) if path is not None else get_config_path()
    try:
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_config(updates: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    """Non-destructive merge-save preserving unrelated keys (e.g. Lua worker_path)."""
    cfg_path = Path(path) if path is not None else get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    merged = load_config(cfg_path)
    merged.update(updates)
    payload = json.dumps(merged, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".bevel_cfg_", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, cfg_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return merged


# ---------------------------------------------------------------------------
# Color, Time & ASS Formatting Helpers
# ---------------------------------------------------------------------------
def normalize_hex_color(value: str, fallback: str = "#FFFFFF") -> str:
    if not isinstance(value, str):
        return fallback
    s = value.strip()
    if s.startswith("&H") or s.startswith("&h"):
        return ass_bgr_to_hex(s, fallback=fallback)
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3 and re.fullmatch(r"[0-9a-fA-F]{3}", s):
        s = "".join(ch * 2 for ch in s)
    if len(s) == 6 and re.fullmatch(r"[0-9a-fA-F]{6}", s):
        return "#" + s.upper()
    return fallback


def hex_to_rgb(hex_str: str) -> Tuple[int, int, int]:
    norm = normalize_hex_color(hex_str, "#FFFFFF")
    return (int(norm[1:3], 16), int(norm[3:5], 16), int(norm[5:7], 16))


def rgb_to_hex(rgb: Sequence[int]) -> str:
    r, g, b = (max(0, min(255, int(round(c)))) for c in rgb[:3])
    return f"#{r:02X}{g:02X}{b:02X}"


def hex_to_ass_bgr(hex_str: str) -> str:
    r, g, b = hex_to_rgb(hex_str)
    return f"&H{b:02X}{g:02X}{r:02X}&"


def ass_bgr_to_hex(ass_str: str, fallback: str = "#FFFFFF") -> str:
    if not isinstance(ass_str, str):
        return fallback
    m = re.search(r"&[Hh]([0-9a-fA-F]{1,8})&?", ass_str.strip())
    if not m:
        return normalize_hex_color(ass_str, fallback) if ass_str.strip().startswith("#") else fallback
    hex_val = m.group(1).zfill(6)
    if len(hex_val) == 8:
        hex_val = hex_val[2:]  # strip alpha prefix AA in AABBGGRR
    elif len(hex_val) > 6:
        hex_val = hex_val[-6:]
    b = int(hex_val[0:2], 16)
    g = int(hex_val[2:4], 16)
    r = int(hex_val[4:6], 16)
    return f"#{r:02X}{g:02X}{b:02X}"


def opacity_pct_to_ass_alpha(opacity_pct: float) -> str:
    clamped = max(0.0, min(100.0, float(opacity_pct)))
    alpha = int(round((100.0 - clamped) * 2.55))
    alpha = max(0, min(255, alpha))
    return f"&H{alpha:02X}&"


def format_ass_num(val: float, decimals: int = 2) -> str:
    text = f"{float(val):.{decimals}f}".rstrip("0").rstrip(".")
    if text == "-0":
        return "0"
    return text or "0"


def format_ass_time(ms: float) -> str:
    total_cs = max(0, int(round(float(ms) / 10.0)))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def contains_rtl(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            0x0590 <= code <= 0x08FF
            or 0xFB1D <= code <= 0xFDFF
            or 0xFE70 <= code <= 0xFEFF
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class BevelParams:
    style: str = "Inner Bevel"
    technique: str = "Smooth (Rounded)"
    direction: str = "Up (Raised)"
    size_px: int = 5
    depth_pct: int = 100
    soften: float = 1.2
    angle: float = 120.0
    altitude: float = 30.0
    contour: str = "Linear"
    highlight_color: str = "#FFFFFF"
    highlight_opacity: int = 75
    shadow_color: str = "#000000"
    shadow_opacity: int = 75
    tonal_bands: int = 3
    contour_precision: float = 1.2
    nudge_x: float = 0.0
    nudge_y: float = 0.0
    vectorize_base: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BevelParams":
        return cls(
            style=str(data.get("style", cls.style)) if data.get("style") in STYLES else cls.style,
            technique=str(data.get("technique", cls.technique)) if data.get("technique") in TECHNIQUES else cls.technique,
            direction=str(data.get("direction", cls.direction)) if data.get("direction") in DIRECTIONS else cls.direction,
            size_px=max(1, min(30, int(round(float(data.get("size_px", cls.size_px)))))),
            depth_pct=max(10, min(500, int(round(float(data.get("depth_pct", cls.depth_pct)))))),
            soften=max(0.0, min(10.0, float(data.get("soften", cls.soften)))),
            angle=float(data.get("angle", cls.angle)) % 360.0,
            altitude=max(0.0, min(90.0, float(data.get("altitude", cls.altitude)))),
            contour=str(data.get("contour", cls.contour)) if data.get("contour") in CONTOURS else cls.contour,
            highlight_color=normalize_hex_color(str(data.get("highlight_color", cls.highlight_color)), "#FFFFFF"),
            highlight_opacity=max(0, min(100, int(round(float(data.get("highlight_opacity", cls.highlight_opacity)))))),
            shadow_color=normalize_hex_color(str(data.get("shadow_color", cls.shadow_color)), "#000000"),
            shadow_opacity=max(0, min(100, int(round(float(data.get("shadow_opacity", cls.shadow_opacity)))))),
            tonal_bands=max(1, min(5, int(round(float(data.get("tonal_bands", cls.tonal_bands)))))),
            contour_precision=max(0.4, min(3.0, float(data.get("contour_precision", cls.contour_precision)))),
            nudge_x=max(-10.0, min(10.0, float(data.get("nudge_x", cls.nudge_x)))),
            nudge_y=max(-10.0, min(10.0, float(data.get("nudge_y", cls.nudge_y)))),
            vectorize_base=bool(data.get("vectorize_base", cls.vectorize_base)),
        )


@dataclasses.dataclass
class SubtitleLineSpec:
    text: str = "أهلاً بكم — Bevel 3D"
    line_index: int = 0
    layer: int = 0
    start_time: int = 0
    end_time: int = 5000
    style_name: str = "Default"
    actor: str = ""
    effect: str = ""
    font_name: str = ""
    font_path: str = ""
    font_size: float = 72.0
    bold: bool = True
    italic: bool = False
    fill_color: str = "#3A86FF"
    outline_color: str = "#000000"
    fill_alpha: Optional[str] = None
    outline_alpha: Optional[str] = None
    bord: float = 0.0
    shad: float = 0.0
    an: int = 5
    pos_x: float = 960.0
    pos_y: float = 540.0
    move: Optional[List[float]] = None
    fscx: float = 100.0
    fscy: float = 100.0
    frz: float = 0.0
    fad: Optional[List[int]] = None
    play_res_x: int = 1920
    play_res_y: int = 1080

    @classmethod
    def from_payload_dict(
        cls,
        raw: Dict[str, Any],
        play_res_x: int = 1920,
        play_res_y: int = 1080,
    ) -> "SubtitleLineSpec":
        prx = int(raw.get("play_res_x") or play_res_x or 1920)
        pry = int(raw.get("play_res_y") or play_res_y or 1080)
        pos_x = raw.get("pos_x")
        pos_y = raw.get("pos_y")
        if pos_x is None:
            pos_x = prx / 2.0
        if pos_y is None:
            pos_y = pry / 2.0
        an = int(raw.get("an") or 5)
        if an < 1 or an > 9:
            an = 5
        move_raw = raw.get("move")
        move_list: Optional[List[float]] = None
        if isinstance(move_raw, (list, tuple)) and len(move_raw) in (4, 6):
            move_list = [float(v) for v in move_raw]
            if raw.get("pos_x") is None:
                pos_x = move_list[0]
            if raw.get("pos_y") is None:
                pos_y = move_list[1]
        fad_raw = raw.get("fad")
        fad_list: Optional[List[int]] = None
        if isinstance(fad_raw, (list, tuple)) and len(fad_raw) == 2:
            fad_list = [max(0, int(round(float(fad_raw[0])))), max(0, int(round(float(fad_raw[1]))))]

        return cls(
            text=str(raw.get("text", "")),
            line_index=int(raw.get("line_index", 0) or 0),
            layer=int(raw.get("layer", 0) or 0),
            start_time=int(raw.get("start_time", 0) or 0),
            end_time=int(raw.get("end_time", 5000) or 5000),
            style_name=str(raw.get("style_name") or raw.get("style") or "Default"),
            actor=str(raw.get("actor") or ""),
            effect=str(raw.get("effect") or ""),
            font_name=str(raw.get("font_name") or ""),
            font_path=str(raw.get("font_path") or ""),
            font_size=max(4.0, float(raw.get("font_size") or 72.0)),
            bold=bool(raw.get("bold", False)),
            italic=bool(raw.get("italic", False)),
            fill_color=normalize_hex_color(str(raw.get("fill_color") or "#FFFFFF"), "#FFFFFF"),
            outline_color=normalize_hex_color(str(raw.get("outline_color") or "#000000"), "#000000"),
            fill_alpha=raw.get("fill_alpha") if isinstance(raw.get("fill_alpha"), str) else None,
            outline_alpha=raw.get("outline_alpha") if isinstance(raw.get("outline_alpha"), str) else None,
            bord=max(0.0, float(raw.get("bord", 0.0) or 0.0)),
            shad=max(0.0, float(raw.get("shad", 0.0) or 0.0)),
            an=an,
            pos_x=float(pos_x),
            pos_y=float(pos_y),
            move=move_list,
            fscx=max(5.0, float(raw.get("fscx", 100.0) or 100.0)),
            fscy=max(5.0, float(raw.get("fscy", 100.0) or 100.0)),
            frz=float(raw.get("frz", 0.0) or 0.0),
            fad=fad_list,
            play_res_x=prx,
            play_res_y=pry,
        )


@dataclasses.dataclass
class GlyphRenderResult:
    alpha: np.ndarray
    binary_mask: np.ndarray
    anchor_x: float
    anchor_y: float
    text_bbox: Tuple[int, int, int, int]
    font_path: str
    raqm_enabled: bool
    px_size: int


@dataclasses.dataclass
class BevelMaps:
    inner_highlight: np.ndarray
    inner_shadow: np.ndarray
    outer_highlight: np.ndarray
    outer_shadow: np.ndarray
    inner_active: np.ndarray
    outer_active: np.ndarray


@dataclasses.dataclass
class GeneratedAssResult:
    lines: List[Dict[str, Any]]
    vertex_count: int
    glyph: GlyphRenderResult
    maps: BevelMaps


# ---------------------------------------------------------------------------
# Cross-Platform Font Discovery & ASS Metric Calibration
# ---------------------------------------------------------------------------
def _scan_font_dirs(dirs: Sequence[Path]) -> List[Tuple[str, str, str]]:
    found: List[Tuple[str, str, str]] = []
    seen = set()
    for base in dirs:
        if not base.is_dir():
            continue
        for root, _, files in os.walk(base):
            for fname in files:
                if not fname.lower().endswith((".ttf", ".otf", ".ttc")):
                    continue
                fpath = os.path.join(root, fname)
                if fpath in seen:
                    continue
                seen.add(fpath)
                stem = Path(fname).stem
                style = "Regular"
                if re.search(r"bold.*italic|bi$", stem, re.I):
                    style = "Bold Italic"
                elif re.search(r"bold", stem, re.I):
                    style = "Bold"
                elif re.search(r"italic|oblique", stem, re.I):
                    style = "Italic"
                family = re.sub(r"[-_](BoldItalic|BoldOblique|Bold|Italic|Oblique|Regular|Medium|Light|SemiBold)$", "", stem, flags=re.I)
                family = family.replace("_", " ").strip() or stem
                found.append((family, style, fpath))
    return found


def _parse_win_font_name_and_style(raw_name: str) -> Tuple[str, str]:
    """Split a Windows Registry or GDI font description into (family, style)."""
    clean_name = re.sub(
        r"\s*\((?:TrueType|OpenType|All Res|WGL)\)\s*$",
        "",
        raw_name.strip(),
        flags=re.I,
    ).strip()
    # Handle TTC multi-font registry entries separated by " & " by taking the primary name
    if " & " in clean_name:
        clean_name = clean_name.split(" & ", 1)[0].strip()

    style = "Regular"
    family = clean_name
    if re.search(r"\b(?:Bold\s+Italic|Bold\s+Oblique|BoldItalic)\b", clean_name, re.I):
        style = "Bold Italic"
        family = re.sub(r"\s*\b(?:Bold\s+Italic|Bold\s+Oblique|BoldItalic)\b", "", clean_name, flags=re.I).strip()
    elif re.search(r"\b(?:Bold|Heavy|Black|SemiBold|DemiBold)\b", clean_name, re.I):
        style = "Bold"
        family = re.sub(r"\s*\b(?:Bold|Heavy|Black|SemiBold|DemiBold)\b", "", clean_name, flags=re.I).strip()
    elif re.search(r"\b(?:Italic|Oblique)\b", clean_name, re.I):
        style = "Italic"
        family = re.sub(r"\s*\b(?:Italic|Oblique)\b", "", clean_name, flags=re.I).strip()
    family = re.sub(r"\s*\bRegular\b\s*$", "", family, flags=re.I).strip()
    return (family or clean_name, style)


class _LOGFONTW(ctypes.Structure):
    _fields_ = [
        ("lfHeight", ctypes.c_int32),
        ("lfWidth", ctypes.c_int32),
        ("lfEscapement", ctypes.c_int32),
        ("lfOrientation", ctypes.c_int32),
        ("lfWeight", ctypes.c_int32),
        ("lfItalic", ctypes.c_uint8),
        ("lfUnderline", ctypes.c_uint8),
        ("lfStrikeOut", ctypes.c_uint8),
        ("lfCharSet", ctypes.c_uint8),
        ("lfOutPrecision", ctypes.c_uint8),
        ("lfClipPrecision", ctypes.c_uint8),
        ("lfQuality", ctypes.c_uint8),
        ("lfPitchAndFamily", ctypes.c_uint8),
        ("lfFaceName", ctypes.c_wchar * 32),
    ]


class _ENUMLOGFONTEXW(ctypes.Structure):
    _fields_ = [
        ("elfLogFont", _LOGFONTW),
        ("elfFullName", ctypes.c_wchar * 64),
        ("elfStyle", ctypes.c_wchar * 32),
        ("elfScript", ctypes.c_wchar * 32),
    ]


_GDI32_CONFIGURED = False


def _get_win32_gdi32() -> Any:
    """Return ctypes.windll.gdi32 with explicit 64-bit-safe argtypes and restype."""
    global _GDI32_CONFIGURED
    gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
    if not _GDI32_CONFIGURED:
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = ctypes.c_int
        gdi32.CreateFontIndirectW.argtypes = [ctypes.c_void_p]
        gdi32.CreateFontIndirectW.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = ctypes.c_int
        gdi32.GetTextFaceW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        gdi32.GetTextFaceW.restype = ctypes.c_int
        gdi32.GetFontData.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        gdi32.GetFontData.restype = ctypes.c_uint32
        gdi32.GetFontResourceInfoW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        gdi32.GetFontResourceInfoW.restype = ctypes.c_int
        gdi32.EnumFontFamiliesExW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.c_uint32,
        ]
        gdi32.EnumFontFamiliesExW.restype = ctypes.c_int
        _GDI32_CONFIGURED = True
    return gdi32


def _gdi_font_resource_description(font_path: str) -> str:
    """Query Windows GDI GetFontResourceInfoW (QFR_DESCRIPTION=1) for a font file's true face name."""
    if os.name != "nt":
        return ""
    try:
        gdi32 = _get_win32_gdi32()
        qfr_description = 1
        cb = ctypes.c_uint32(0)
        ok = gdi32.GetFontResourceInfoW(str(font_path), ctypes.byref(cb), None, qfr_description)
        if not ok or cb.value == 0:
            return ""
        buf = ctypes.create_unicode_buffer(cb.value // 2 + 2)
        ok = gdi32.GetFontResourceInfoW(str(font_path), ctypes.byref(cb), buf, qfr_description)
        if not ok:
            return ""
        return buf.value.strip()
    except Exception:
        return ""


def _gdi_font_resource_logfont_style(font_path: str) -> Optional[Tuple[bool, bool]]:
    """Query Windows GDI GetFontResourceInfoW (QFR_LOGFONT=2) for (is_bold, is_italic)."""
    if os.name != "nt":
        return None
    try:
        gdi32 = _get_win32_gdi32()
        qfr_logfont = 2
        lf = _LOGFONTW()
        cb = ctypes.c_uint32(ctypes.sizeof(lf))
        ok = gdi32.GetFontResourceInfoW(str(font_path), ctypes.byref(cb), ctypes.byref(lf), qfr_logfont)
        if not ok:
            return None
        return (lf.lfWeight >= 600, lf.lfItalic != 0)
    except Exception:
        return None


def _valid_sfnt_header(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1", b"ttcf")


def _extract_windows_gdi_font_bytes(font_name: str, bold: bool = False, italic: bool = False) -> Optional[bytes]:
    """Extract raw TTF/OTF/TTC font bytes from active Windows GDI (finds NexusFont AddFontResourceW fonts)."""
    req = (font_name or "").strip()
    if os.name != "nt" or not req:
        return None
    gdi_error = 0xFFFFFFFF
    ttcf_tag = 0x66637474  # 'ttcf' in little-endian DWORD
    hdc = None
    hfont = None
    old_font = None
    try:
        gdi32 = _get_win32_gdi32()
        hdc = gdi32.CreateCompatibleDC(None)
        if not hdc:
            return None

        lf = _LOGFONTW()
        lf.lfHeight = -32
        lf.lfWeight = 700 if bold else 400
        lf.lfItalic = 1 if italic else 0
        lf.lfCharSet = 1  # DEFAULT_CHARSET
        lf.lfOutPrecision = 7  # OUT_TT_PRECIS
        lf.lfFaceName = req[:31]

        hfont = gdi32.CreateFontIndirectW(ctypes.byref(lf))
        if not hfont:
            return None
        old_font = gdi32.SelectObject(hdc, hfont)

        # Reject GDI substitution (e.g. Arial / MS Sans Serif) if requested family isn't actually loaded
        face_buf = ctypes.create_unicode_buffer(64)
        gdi32.GetTextFaceW(hdc, 64, face_buf)
        actual = face_buf.value.strip()
        if not actual:
            return None
        req_l = req.lower()
        act_l = actual.lower()
        if act_l != req_l and not (len(req_l) >= 31 and act_l == req_l[:31]):
            return None

        def _read_table(dw_table: int) -> Optional[bytes]:
            sz = int(gdi32.GetFontData(hdc, dw_table, 0, None, 0))
            if sz <= 0 or sz >= gdi_error:
                return None
            buf = (ctypes.c_ubyte * sz)()
            got = int(gdi32.GetFontData(hdc, dw_table, 0, buf, sz))
            if got != sz:
                return None
            return bytes(buf)

        raw = _read_table(0)
        if raw and _valid_sfnt_header(raw):
            return raw
        raw_ttc = _read_table(ttcf_tag)
        if raw_ttc and _valid_sfnt_header(raw_ttc):
            return raw_ttc
        return None
    except Exception:
        return None
    finally:
        try:
            gdi32 = _get_win32_gdi32()
            if hdc and old_font:
                gdi32.SelectObject(hdc, old_font)
            if hfont:
                gdi32.DeleteObject(hfont)
            if hdc:
                gdi32.DeleteDC(hdc)
        except Exception:
            pass


@functools.lru_cache(maxsize=128)
def _extract_windows_gdi_font(font_name: str, bold: bool = False, italic: bool = False) -> Optional[str]:
    """Extract an active Windows GDI font (including NexusFont-loaded fonts) into a cached temp file."""
    raw = _extract_windows_gdi_font_bytes(font_name, bold=bold, italic=italic)
    if not raw:
        return None
    ext = ".otf" if raw[:4] == b"OTTO" else (".ttc" if raw[:4] == b"ttcf" else ".ttf")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    try:
        _GDI_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        out_path = _GDI_CACHE_DIR / f"{digest}{ext}"
        if not out_path.is_file() or out_path.stat().st_size != len(raw):
            fd, tmp_name = tempfile.mkstemp(prefix=".gdi_", suffix=".tmp", dir=str(_GDI_CACHE_DIR))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp_name, out_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                return None
        # Verify Pillow/FreeType can load the extracted font
        ImageFont.truetype(str(out_path), 16)
        return str(out_path)
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def _enumerate_windows_gdi_families() -> List[str]:
    """List all active font family names known to Windows GDI (including NexusFont fonts)."""
    if os.name != "nt":
        return []
    found: Dict[str, str] = {}
    hdc = None
    try:
        gdi32 = _get_win32_gdi32()
        hdc = gdi32.CreateCompatibleDC(None)
        if not hdc:
            return []

        enum_proc_type = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            ctypes.c_int,
            ctypes.POINTER(_ENUMLOGFONTEXW),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_ssize_t,
        )

        def _cb(lpelfe: Any, _lpntme: Any, _font_type: int, _lparam: int) -> int:
            try:
                name = lpelfe.contents.elfLogFont.lfFaceName.strip()
                if name and not name.startswith("@"):
                    key = name.lower()
                    if key not in found:
                        found[key] = name
            except Exception:
                pass
            return 1

        lf = _LOGFONTW()
        lf.lfCharSet = 1  # DEFAULT_CHARSET
        lf.lfFaceName = ""
        cb = enum_proc_type(_cb)
        gdi32.EnumFontFamiliesExW(hdc, ctypes.byref(lf), cb, 0, 0)
    except Exception:
        return []
    finally:
        if hdc:
            try:
                _get_win32_gdi32().DeleteDC(hdc)
            except Exception:
                pass
    return sorted(found.values(), key=lambda s: s.lower())


def _cmap_fmt4_glyph_id(data: bytes, sub_off: int, cp: int) -> int:
    if sub_off + 14 > len(data) or cp > 0xFFFF:
        return 0
    seg_count_x2 = struct.unpack_from(">H", data, sub_off + 6)[0]
    seg_count = seg_count_x2 // 2
    end_off = sub_off + 14
    start_off = end_off + seg_count_x2 + 2
    delta_off = start_off + seg_count_x2
    range_off = delta_off + seg_count_x2
    if range_off + seg_count_x2 > len(data):
        return 0
    for i in range(seg_count):
        end_code = struct.unpack_from(">H", data, end_off + i * 2)[0]
        if cp > end_code:
            continue
        start_code = struct.unpack_from(">H", data, start_off + i * 2)[0]
        if cp < start_code:
            return 0
        id_delta = struct.unpack_from(">h", data, delta_off + i * 2)[0]
        id_range_pos = range_off + i * 2
        id_range_offset = struct.unpack_from(">H", data, id_range_pos)[0]
        if id_range_offset == 0:
            return (cp + id_delta) & 0xFFFF
        glyph_pos = id_range_pos + id_range_offset + (cp - start_code) * 2
        if glyph_pos + 2 > len(data):
            return 0
        gid = struct.unpack_from(">H", data, glyph_pos)[0]
        return 0 if gid == 0 else ((gid + id_delta) & 0xFFFF)
    return 0


def _cmap_fmt12_glyph_id(data: bytes, sub_off: int, cp: int) -> int:
    if sub_off + 16 > len(data):
        return 0
    num_groups = struct.unpack_from(">I", data, sub_off + 12)[0]
    pos = sub_off + 16
    if pos + num_groups * 12 > len(data):
        return 0
    for _ in range(num_groups):
        start_char, end_char, start_gid = struct.unpack_from(">III", data, pos)
        if cp < start_char:
            return 0
        if start_char <= cp <= end_char:
            return start_gid + (cp - start_char)
        pos += 12
    return 0


def _check_cmap_arabic(data: bytes, cmap_off: int, cmap_len: int) -> Optional[bool]:
    if cmap_off + 4 > len(data) or cmap_len < 4:
        return None
    cmap_end = min(len(data), cmap_off + cmap_len)
    num_tables = struct.unpack_from(">H", data, cmap_off + 2)[0]
    chosen: List[Tuple[int, int]] = []
    for i in range(num_tables):
        rec = cmap_off + 4 + i * 8
        if rec + 8 > cmap_end:
            break
        pid, eid, rel_off = struct.unpack_from(">HHI", data, rec)
        sub_off = cmap_off + rel_off
        if sub_off + 4 > cmap_end:
            continue
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        if (pid == 3 and eid == 10 and fmt == 12) or (pid == 0 and fmt == 12):
            chosen.append((3, sub_off))
        elif (pid == 3 and eid == 1 and fmt == 4) or (pid == 0 and fmt == 4):
            chosen.append((2, sub_off))
    if not chosen:
        return None
    chosen.sort(key=lambda item: item[0], reverse=True)
    probe_cps = (0x0627, 0x0628, 0x0644)  # Alef, Beh, Lam
    for _, sub_off in chosen:
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        try:
            if fmt == 12:
                return all(_cmap_fmt12_glyph_id(data, sub_off, cp) != 0 for cp in probe_cps)
            if fmt == 4:
                return all(_cmap_fmt4_glyph_id(data, sub_off, cp) != 0 for cp in probe_cps)
        except Exception:
            continue
    return None


@functools.lru_cache(maxsize=256)
def read_sfnt_info(font_path: str, face_index: int = 0) -> Dict[str, Any]:
    """Read vertical metrics, style flags, family name, and Arabic cmap coverage from TTF/OTF/TTC."""
    info: Dict[str, Any] = {
        "upm": 1000,
        "win_asc": 0,
        "win_desc": 0,
        "hhea_asc": 0,
        "hhea_desc": 0,
        "typo_asc": 0,
        "typo_desc": 0,
        "is_italic": False,
        "is_bold": False,
        "family_name": "",
        "has_arabic": None,
    }
    try:
        data = Path(font_path).read_bytes()
        if len(data) < 12:
            return info
        offset = 0
        if data[:4] == b"ttcf":
            num_fonts = struct.unpack_from(">I", data, 8)[0]
            if num_fonts <= 0:
                return info
            fi = min(max(0, face_index), num_fonts - 1)
            if 12 + (fi + 1) * 4 > len(data):
                return info
            offset = struct.unpack_from(">I", data, 12 + fi * 4)[0]
        if offset + 12 > len(data):
            return info
        num_tables = struct.unpack_from(">H", data, offset + 4)[0]
        tables: Dict[str, Tuple[int, int]] = {}
        for i in range(num_tables):
            rec = offset + 12 + i * 16
            if rec + 16 > len(data):
                break
            tag = data[rec : rec + 4].decode("ascii", "ignore")
            toff, tlen = struct.unpack_from(">II", data, rec + 8)
            tables[tag] = (toff, tlen)

        mac_style = 0
        if "head" in tables and tables["head"][1] >= 46 and tables["head"][0] + 46 <= len(data):
            ho = tables["head"][0]
            upm = struct.unpack_from(">H", data, ho + 18)[0]
            if upm > 0:
                info["upm"] = upm
            mac_style = struct.unpack_from(">H", data, ho + 44)[0]

        if "hhea" in tables and tables["hhea"][1] >= 8 and tables["hhea"][0] + 8 <= len(data):
            info["hhea_asc"], info["hhea_desc"] = struct.unpack_from(">hh", data, tables["hhea"][0] + 4)

        fs_sel = 0
        weight_class = 0
        if "OS/2" in tables and tables["OS/2"][1] >= 78 and tables["OS/2"][0] + 78 <= len(data):
            oo = tables["OS/2"][0]
            weight_class = struct.unpack_from(">H", data, oo + 4)[0]
            fs_sel = struct.unpack_from(">H", data, oo + 62)[0]
            info["typo_asc"], info["typo_desc"] = struct.unpack_from(">hh", data, oo + 68)
            info["win_asc"], info["win_desc"] = struct.unpack_from(">HH", data, oo + 74)

        if "name" in tables and tables["name"][1] >= 6 and tables["name"][0] + 6 <= len(data):
            no, nlen = tables["name"]
            n_end = min(len(data), no + nlen)
            count, str_off = struct.unpack_from(">HH", data, no + 2)
            best_prio = -1
            for i in range(count):
                r = no + 6 + i * 12
                if r + 12 > n_end:
                    break
                pid, eid, lid, nid, slen, soff = struct.unpack_from(">HHHHHH", data, r)
                if nid != 1:
                    continue
                s_start = no + str_off + soff
                s_end = s_start + slen
                if s_end > len(data):
                    continue
                raw_s = data[s_start:s_end]
                if pid == 3 and eid in (1, 10):
                    prio = 3 if lid == 0x0409 else 2
                    try:
                        val = raw_s.decode("utf-16-be").strip()
                    except Exception:
                        continue
                elif pid == 1 and eid == 0:
                    prio = 1
                    val = raw_s.decode("latin-1", "ignore").strip()
                else:
                    continue
                if val and prio > best_prio:
                    best_prio = prio
                    info["family_name"] = val

        if "cmap" in tables:
            co, clen = tables["cmap"]
            info["has_arabic"] = _check_cmap_arabic(data, co, clen)

        info["is_italic"] = bool((mac_style & 0x0002) or (fs_sel & 0x0001) or (fs_sel & 0x0200))
        info["is_bold"] = bool((mac_style & 0x0001) or (fs_sel & 0x0020) or (weight_class >= 600))
    except Exception:
        pass
    return info


def _style_from_flags(is_bold: bool, is_italic: bool) -> str:
    if is_bold and is_italic:
        return "Bold Italic"
    if is_bold:
        return "Bold"
    if is_italic:
        return "Italic"
    return "Regular"


def _collect_windows_registry_fonts() -> List[Tuple[str, str, str]]:
    """Enumerate Windows system + font-manager (e.g. NexusFont) fonts via winreg + GDI."""
    fonts: List[Tuple[str, str, str]] = []
    seen = set()

    try:
        import winreg  # type: ignore
    except ImportError:
        return fonts

    reg_locations = [
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts",
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts",
        ),
    ]

    for hive, subkey, font_dir in reg_locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                idx = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if not isinstance(val, str) or not val.strip():
                        continue
                    expanded = os.path.expandvars(val.strip())
                    fpath = Path(expanded)
                    if not fpath.is_absolute():
                        fpath = font_dir / expanded
                    if not fpath.is_file() or fpath.suffix.lower() not in (".ttf", ".otf", ".ttc"):
                        continue

                    path_str = str(fpath)
                    family, style = _parse_win_font_name_and_style(str(name))
                    key_id = (family.lower(), style.lower(), path_str.lower())
                    if key_id not in seen:
                        seen.add(key_id)
                        fonts.append((family, style, path_str))

                    # Also enrich with GDI GetFontResourceInfoW description/LOGFONT
                    # so NexusFont-registered fonts with custom filenames resolve by true family name.
                    gdi_desc = _gdi_font_resource_description(path_str)
                    if gdi_desc:
                        g_family, g_style = _parse_win_font_name_and_style(gdi_desc)
                        lf_flags = _gdi_font_resource_logfont_style(path_str)
                        if lf_flags is not None:
                            g_style = _style_from_flags(lf_flags[0], lf_flags[1])
                        g_key = (g_family.lower(), g_style.lower(), path_str.lower())
                        if g_key not in seen:
                            seen.add(g_key)
                            fonts.append((g_family, g_style, path_str))
        except OSError:
            continue

    return fonts


@functools.lru_cache(maxsize=1)
def list_system_fonts() -> List[Tuple[str, str, str]]:
    """Return sorted list of (family, style, file_path)."""
    fonts: List[Tuple[str, str, str]] = []
    seen = set()

    if os.name == "nt":
        fonts = _collect_windows_registry_fonts()
        if not fonts:
            fonts = _scan_font_dirs([
                Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts",
            ])
    else:
        fc_list = shutil.which("fc-list")
        if fc_list:
            try:
                proc = subprocess.run(
                    [fc_list, ":", "file", "family", "style"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                for line in proc.stdout.splitlines():
                    # Format: /path/to/font.ttf: Family,AltFamily:style=Bold,Gras
                    parts = line.split(":", 2)
                    if len(parts) < 2:
                        continue
                    fpath = parts[0].strip()
                    if not fpath or not os.path.isfile(fpath):
                        continue
                    if not fpath.lower().endswith((".ttf", ".otf", ".ttc")):
                        continue
                    family = parts[1].split(",")[0].strip()
                    style = "Regular"
                    if len(parts) >= 3:
                        raw_style = parts[2].strip()
                        if raw_style.startswith("style="):
                            raw_style = raw_style[6:]
                        style = raw_style.split(",")[0].strip() or "Regular"
                    if not family:
                        family = Path(fpath).stem
                    key_id = (family.lower(), style.lower(), fpath)
                    if key_id not in seen:
                        seen.add(key_id)
                        fonts.append((family, style, fpath))
            except Exception:
                pass

        if not fonts:
            fonts = _scan_font_dirs([
                Path("/usr/share/fonts"),
                Path("/usr/local/share/fonts"),
                Path.home() / ".local" / "share" / "fonts",
                Path.home() / ".fonts",
                Path("/Library/Fonts"),
                Path("/System/Library/Fonts"),
            ])

    fonts.sort(key=lambda item: (item[0].lower(), item[1].lower(), item[2].lower()))
    return fonts


@functools.lru_cache(maxsize=1)
def _get_font_lookup_map() -> Dict[str, List[Tuple[str, str]]]:
    """Cached lowercase family -> [(style, file_path), ...] map for instant lookups."""
    lookup: Dict[str, List[Tuple[str, str]]] = {}
    for family, style, fpath in list_system_fonts():
        lookup.setdefault(family.lower(), []).append((style, fpath))
    return lookup


def list_font_families() -> List[str]:
    seen = set()
    families: List[str] = []
    for fam, _, _ in list_system_fonts():
        key = fam.lower()
        if key not in seen:
            seen.add(key)
            families.append(fam)
    if os.name == "nt":
        for fam in _enumerate_windows_gdi_families():
            key = fam.lower()
            if key not in seen:
                seen.add(key)
                families.append(fam)
    families.sort(key=lambda s: s.lower())
    return families


def _style_score(style_str: str, bold: bool, italic: bool) -> int:
    s = style_str.lower()
    is_bold = any(k in s for k in ("bold", "heavy", "black", "demibold", "semibold"))
    is_italic = any(k in s for k in ("italic", "oblique", "slanted"))
    score = 0
    score += 4 if is_bold == bold else 0
    score += 2 if is_italic == italic else 0
    if not bold and not italic and ("regular" in s or "book" in s or "normal" in s or "medium" in s):
        score += 1
    return score


def _style_matches_exact(style_str: str, bold: bool, italic: bool) -> bool:
    s = style_str.lower()
    is_bold = any(k in s for k in ("bold", "heavy", "black", "demibold", "semibold"))
    is_italic = any(k in s for k in ("italic", "oblique", "slanted"))
    return (is_bold == bold) and (is_italic == italic)


def resolve_font_file(
    font_name: str,
    bold: bool = False,
    italic: bool = False,
    custom_path: str = "",
    prefer_arabic: bool = False,
) -> Optional[str]:
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    if font_name and os.path.isfile(font_name):
        return font_name

    lookup = _get_font_lookup_map()
    fonts = list_system_fonts()
    target = (font_name or "").strip().lower()

    # 1. Exact family match from cached Registry / Fontconfig font map
    if target:
        candidates = lookup.get(target)
        if candidates:
            best_style, best_path = max(candidates, key=lambda item: _style_score(item[0], bold, italic))
            # On Windows, if Bold/Italic variant wasn't in Registry, check active GDI
            # in case NexusFont loaded that variant dynamically.
            if os.name == "nt" and (bold or italic) and not _style_matches_exact(best_style, bold, italic):
                gdi_variant = _extract_windows_gdi_font(font_name, bold=bold, italic=italic)
                if gdi_variant:
                    return gdi_variant
            return best_path

    # 2. Windows Active GDI lookup (finds fonts temporarily loaded by NexusFont via AddFontResourceW)
    if os.name == "nt" and target:
        gdi_path = _extract_windows_gdi_font(font_name, bold=bold, italic=italic)
        if gdi_path:
            return gdi_path

    # 3. Safe word-boundary prefix match (never arbitrary substring matches that grab unrelated Latin fonts)
    if target:
        prefix = [
            item
            for item in fonts
            if item[0].lower().startswith(target + " ") or item[0].lower().startswith(target + "-")
        ]
        if prefix:
            best = max(prefix, key=lambda item: _style_score(item[1], bold, italic))
            if not prefer_arabic or read_sfnt_info(best[2]).get("has_arabic") is not False:
                return best[2]

    # 4. Try fc-match on Unix if installed and target provided
    if os.name != "nt" and target:
        fc_match = shutil.which("fc-match")
        if fc_match:
            pattern = f"{font_name.strip()}:weight={'bold' if bold else 'regular'}:slant={'italic' if italic else 'roman'}"
            try:
                proc = subprocess.run(
                    [fc_match, "-f", "%{file}\n", pattern],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                matched = proc.stdout.strip().splitlines()
                if matched and os.path.isfile(matched[0]):
                    if not prefer_arabic or read_sfnt_info(matched[0]).get("has_arabic") is not False:
                        return matched[0]
            except Exception:
                pass

    # 5. Fallback Arabic-capable font chain (verified via SFNT cmap when prefer_arabic=True)
    if prefer_arabic and os.name != "nt":
        fc_match = shutil.which("fc-match")
        if fc_match:
            pattern = f":lang=ar:weight={'bold' if bold else 'regular'}:slant={'italic' if italic else 'roman'}"
            try:
                proc = subprocess.run(
                    [fc_match, "-f", "%{file}\n", pattern],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                matched = proc.stdout.strip().splitlines()
                if matched and os.path.isfile(matched[0]):
                    return matched[0]
            except Exception:
                pass

    for fallback_name in ARABIC_FALLBACK_FONTS:
        fl = fallback_name.lower()
        candidates = lookup.get(fl)
        if candidates:
            best = max(candidates, key=lambda item: _style_score(item[0], bold, italic))
            if not prefer_arabic or read_sfnt_info(best[1]).get("has_arabic") is True:
                return best[1]

    if prefer_arabic:
        for _, _, fpath in fonts:
            if read_sfnt_info(fpath).get("has_arabic") is True:
                return fpath

    if fonts:
        return fonts[0][2]
    return None


def _load_pil_font(font_path: str, px_size: int) -> Tuple[ImageFont.FreeTypeFont, bool]:
    use_raqm = raqm_available()
    layout = ImageFont.Layout.RAQM if use_raqm else ImageFont.Layout.BASIC
    try:
        return ImageFont.truetype(font_path, px_size, layout_engine=layout), use_raqm
    except Exception:
        return ImageFont.truetype(font_path, px_size, layout_engine=ImageFont.Layout.BASIC), False


def get_ass_font_metrics(
    font_path: str,
    ass_fs: float,
    supersample: int = SUPERSAMPLE,
) -> Tuple[int, float, float, Dict[str, Any]]:
    """Compute Pillow em-size and OS/2 ascender/descender matching VSFilter/libass real-dimension sizing.

    Returns (em_px, win_asc_px, win_desc_px, sfnt_info).
    """
    info = read_sfnt_info(font_path)
    upm = max(1.0, float(info.get("upm") or 1000))
    win_asc = int(info.get("win_asc") or 0)
    win_desc = int(info.get("win_desc") or 0)
    hhea_asc = int(info.get("hhea_asc") or 0)
    hhea_desc = int(info.get("hhea_desc") or 0)
    typo_asc = int(info.get("typo_asc") or 0)
    typo_desc = int(info.get("typo_desc") or 0)

    if win_asc + win_desc > 0:
        metric_asc = float(win_asc)
        metric_desc = float(win_desc)
    elif hhea_asc - hhea_desc > 0:
        metric_asc = float(hhea_asc)
        metric_desc = float(-hhea_desc)
    elif typo_asc - typo_desc > 0:
        metric_asc = float(typo_asc)
        metric_desc = float(-typo_desc)
    else:
        ref_size = 200
        ref_font, _ = _load_pil_font(font_path, ref_size)
        asc, desc = ref_font.getmetrics()
        upm = float(ref_size)
        metric_asc = float(abs(asc))
        metric_desc = float(abs(desc))

    metric_h = max(1.0, metric_asc + metric_desc)
    em_px = max(6, int(round(float(ass_fs) * float(supersample) * upm / metric_h)))
    win_asc_px = float(em_px) * metric_asc / upm
    win_desc_px = float(em_px) * metric_desc / upm
    return em_px, win_asc_px, win_desc_px, info


def calibrate_ass_font_size(font_path: str, ass_fs: float, supersample: int = SUPERSAMPLE) -> int:
    """Calibrate Pillow em-size so rendered height matches VSFilter/libass OS/2 real-dimension sizing."""
    return get_ass_font_metrics(font_path, ass_fs, supersample=supersample)[0]


# ---------------------------------------------------------------------------
# Video Frame Extraction (OpenCV + FFmpeg CLI Fallback)
# ---------------------------------------------------------------------------
def extract_video_frame(
    video_path: str,
    time_ms: float = 0.0,
    frame_index: Optional[int] = None,
) -> Optional[Image.Image]:
    if not video_path or not os.path.isfile(video_path):
        return None

    # Primary: OpenCV VideoCapture
    try:
        cap = cv2.VideoCapture(video_path)
        if cap.isOpened():
            try:
                if frame_index is not None and frame_index >= 0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, float(frame_index))
                elif time_ms > 0:
                    cap.set(cv2.CAP_PROP_POS_MSEC, float(time_ms))
                ok, frame_bgr = cap.read()
                if ok and frame_bgr is not None and frame_bgr.size > 0:
                    frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                    return Image.fromarray(frame_rgb)
            finally:
                cap.release()
    except Exception:
        pass

    # Fallback: ffmpeg CLI
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            seek_sec = max(0.0, float(time_ms) / 1000.0)
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-ss",
                    f"{seek_sec:.3f}",
                    "-i",
                    video_path,
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-",
                ],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout:
                return Image.open(io.BytesIO(proc.stdout)).convert("RGB")
        except Exception:
            pass

    return None


# ---------------------------------------------------------------------------
# 2x Supersampled Arabic & Latin Glyph Mask Renderer
# ---------------------------------------------------------------------------
def _split_ass_lines(text: str) -> List[str]:
    normalized = text.replace("\\N", "\n").replace("\\n", "\n")
    lines = normalized.split("\n")
    return lines if lines else [""]


def render_glyph_mask(line: SubtitleLineSpec, params: BevelParams) -> GlyphRenderResult:
    text_lines = _split_ass_lines(line.text)
    has_rtl = any(contains_rtl(t) for t in text_lines)
    font_path = resolve_font_file(
        line.font_name,
        bold=line.bold,
        italic=line.italic,
        custom_path=line.font_path,
        prefer_arabic=has_rtl,
    )
    if not font_path:
        raise RuntimeError("No usable TrueType/OpenType font found on this system.")

    em_px, win_asc_px, win_desc_px, sfnt_info = get_ass_font_metrics(
        font_path, line.font_size, supersample=SUPERSAMPLE
    )
    font, use_raqm = _load_pil_font(font_path, em_px)
    ft_asc, _ft_desc = font.getmetrics()
    ass_line_height = max(1.0, win_asc_px + win_desc_px)
    apply_faux_italic = bool(line.italic) and not bool(sfnt_info.get("is_italic", False))

    # Measure each line with Raqm/RTL shaping enabled
    line_metrics: List[Tuple[str, str, Tuple[int, int, int, int], int]] = []
    max_w = 0
    for txt in text_lines:
        direction = "rtl" if (use_raqm and contains_rtl(txt)) else ("ltr" if use_raqm else None)
        if not txt:
            line_metrics.append((txt, direction or "ltr", (0, 0, 0, int(round(ass_line_height))), 0))
            continue
        bbox_kwargs: Dict[str, Any] = {}
        if direction is not None:
            bbox_kwargs["direction"] = direction
        bbox = font.getbbox(txt, **bbox_kwargs)
        bw = max(1, bbox[2] - bbox[0])
        max_w = max(max_w, bw)
        line_metrics.append((txt, direction or "ltr", bbox, bw))

    total_h = max(ass_line_height, len(text_lines) * ass_line_height)
    pad = max(64, int(round((params.size_px + params.soften * 3.0 + line.bord + 8) * SUPERSAMPLE)) + 24)
    shear_pad = int(math.ceil(ass_line_height * 0.4)) + 16 if apply_faux_italic else 0
    pad_x = pad + shear_pad

    # Extra vertical margin for Arabic harakat / tall ascenders & descenders
    extra_top = max(24, int(round(ass_line_height * 0.4)))
    extra_bot = max(24, int(round(ass_line_height * 0.4)))

    raw_w = max(16, max_w) + pad_x * 2
    raw_h = max(16, int(math.ceil(total_h))) + pad * 2 + extra_top + extra_bot

    # Horizontal alignment column from \an
    col = (line.an - 1) % 3  # 0=left, 1=center, 2=right
    top_y = float(pad + extra_top)

    if apply_faux_italic:
        alpha_acc = np.zeros((raw_h, raw_w), dtype=np.uint8)
        for idx, (txt, direction, bbox, bw) in enumerate(line_metrics):
            if not txt:
                continue
            if col == 0:
                x = pad_x - bbox[0]
            elif col == 1:
                x = pad_x + (max_w - bw) / 2.0 - bbox[0]
            else:
                x = pad_x + (max_w - bw) - bbox[0]
            baseline_y = top_y + idx * ass_line_height + win_asc_px
            draw_y = baseline_y - float(ft_asc)

            line_canvas = Image.new("L", (raw_w, raw_h), 0)
            line_draw = ImageDraw.Draw(line_canvas)
            text_kwargs: Dict[str, Any] = {"fill": 255}
            if use_raqm:
                text_kwargs["direction"] = direction
            line_draw.text((x, draw_y), txt, font=font, **text_kwargs)
            line_arr = np.array(line_canvas, dtype=np.uint8)

            # Baseline-pivoted horizontal shear: above baseline shifts right (+x), matching libass/VSFilter
            mat = np.array(
                [
                    [1.0, -FAUX_ITALIC_SHEAR, FAUX_ITALIC_SHEAR * baseline_y],
                    [0.0, 1.0, 0.0],
                ],
                dtype=np.float32,
            )
            sheared = cv2.warpAffine(
                line_arr,
                mat,
                (raw_w, raw_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
            np.maximum(alpha_acc, sheared, out=alpha_acc)
        alpha = alpha_acc
    else:
        canvas = Image.new("L", (raw_w, raw_h), 0)
        draw = ImageDraw.Draw(canvas)
        for idx, (txt, direction, bbox, bw) in enumerate(line_metrics):
            if not txt:
                continue
            if col == 0:
                x = pad_x - bbox[0]
            elif col == 1:
                x = pad_x + (max_w - bw) / 2.0 - bbox[0]
            else:
                x = pad_x + (max_w - bw) - bbox[0]
            baseline_y = top_y + idx * ass_line_height + win_asc_px
            draw_y = baseline_y - float(ft_asc)
            text_kwargs = {"fill": 255}
            if use_raqm:
                text_kwargs["direction"] = direction
            draw.text((x, draw_y), txt, font=font, **text_kwargs)
        alpha = np.array(canvas, dtype=np.uint8)

    # Apply \fscx / \fscy scaling if non-100%
    sx = line.fscx / 100.0
    sy = line.fscy / 100.0
    anchor_x = pad_x + (0.0 if col == 0 else (max_w / 2.0 if col == 1 else float(max_w)))
    row = (line.an - 1) // 3  # 0=bottom(1,2,3), 1=middle(4,5,6), 2=top(7,8,9)
    if row == 2:
        anchor_y = top_y
    elif row == 1:
        anchor_y = top_y + total_h / 2.0
    else:
        anchor_y = top_y + total_h

    if abs(sx - 1.0) > 0.005 or abs(sy - 1.0) > 0.005:
        new_w = max(8, int(round(raw_w * sx)))
        new_h = max(8, int(round(raw_h * sy)))
        alpha = cv2.resize(alpha, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        anchor_x *= sx
        anchor_y *= sy

    # Tighten canvas tightly around active ink + bevel padding for fast EDT/contours
    ys, xs = np.nonzero(alpha > 0)
    if xs.size > 0 and ys.size > 0:
        x0 = max(0, int(xs.min()) - pad)
        y0 = max(0, int(ys.min()) - pad)
        x1 = min(alpha.shape[1], int(xs.max()) + pad + 1)
        y1 = min(alpha.shape[0], int(ys.max()) + pad + 1)
        alpha = np.ascontiguousarray(alpha[y0:y1, x0:x1])
        anchor_x -= x0
        anchor_y -= y0
        tight_bbox = (
            int(xs.min()) - x0,
            int(ys.min()) - y0,
            int(xs.max()) - x0 + 1,
            int(ys.max()) - y0 + 1,
        )
    else:
        tight_bbox = (0, 0, alpha.shape[1], alpha.shape[0])

    binary_mask = np.where(alpha >= 127, 255, 0).astype(np.uint8)
    return GlyphRenderResult(
        alpha=alpha,
        binary_mask=binary_mask,
        anchor_x=float(anchor_x),
        anchor_y=float(anchor_y),
        text_bbox=tight_bbox,
        font_path=font_path,
        raqm_enabled=use_raqm,
        px_size=em_px,
    )


# ---------------------------------------------------------------------------
# 3D Bevel & Emboss Surface Normal Engine
# ---------------------------------------------------------------------------
def apply_gloss_contour(u: np.ndarray, contour: str) -> np.ndarray:
    u_c = np.clip(u, 0.0, 1.0).astype(np.float32)
    if contour == "Linear":
        return u_c
    if contour == "Gaussian":
        out = np.exp(-((u_c - 1.0) / 0.45) ** 2)
        return np.where(u_c > 0.02, out, 0.0).astype(np.float32)
    if contour == "Half Round":
        return np.sin(0.5 * math.pi * u_c).astype(np.float32)
    if contour == "Cove":
        return (1.0 - np.sqrt(np.clip(1.0 - u_c * u_c, 0.0, 1.0))).astype(np.float32)
    if contour == "Ring":
        return np.sin(math.pi * u_c).astype(np.float32)
    if contour == "Cone":
        return np.clip(1.0 - np.abs(2.0 * u_c - 1.0), 0.0, 1.0).astype(np.float32)
    return u_c


def compute_bevel_maps(glyph: GlyphRenderResult, params: BevelParams) -> BevelMaps:
    h_img, w_img = glyph.binary_mask.shape
    zeros = np.zeros((h_img, w_img), dtype=np.float32)
    zeros_b = np.zeros((h_img, w_img), dtype=bool)

    if not np.any(glyph.binary_mask):
        return BevelMaps(
            inner_highlight=zeros.copy(),
            inner_shadow=zeros.copy(),
            outer_highlight=zeros.copy(),
            outer_shadow=zeros.copy(),
            inner_active=zeros_b.copy(),
            outer_active=zeros_b.copy(),
        )

    binary = glyph.binary_mask
    inside = binary > 0
    radius = max(1.0, float(params.size_px) * SUPERSAMPLE)

    d_in = cv2.distanceTransform(binary, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    d_out = cv2.distanceTransform(255 - binary, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)

    t_in = np.clip(d_in / radius, 0.0, 1.0)
    t_out = np.clip(d_out / radius, 0.0, 1.0)

    is_smooth = params.technique.startswith("Smooth")
    if is_smooth:
        p_in = np.sin(0.5 * math.pi * t_in).astype(np.float32)
        p_out = np.sin(0.5 * math.pi * t_out).astype(np.float32)
    else:
        p_in = t_in.astype(np.float32)
        p_out = t_out.astype(np.float32)

    outer_band = (~inside) & (d_out <= radius + 1.0)
    style = params.style

    if style == "Inner Bevel":
        height = np.where(inside, p_in, 0.0).astype(np.float32)
        inner_active = inside
        outer_active = zeros_b
    elif style == "Outer Bevel":
        height = np.where(inside, 1.0, 1.0 - p_out).astype(np.float32)
        inner_active = zeros_b
        outer_active = outer_band
    elif style == "Emboss":
        height = np.where(inside, 0.5 + 0.5 * p_in, 0.5 - 0.5 * p_out).astype(np.float32)
        inner_active = inside
        outer_active = outer_band
    else:  # Pillow Emboss
        height = np.where(inside, 0.5 + 0.5 * p_in, 0.5 * p_out).astype(np.float32)
        inner_active = inside
        outer_active = outer_band

    if params.direction.startswith("Down"):
        height = -height

    if is_smooth and params.soften > 0.0:
        sigma = max(0.35, float(params.soften) * 0.45)
        height = cv2.GaussianBlur(height, (0, 0), sigmaX=sigma, sigmaY=sigma)
    elif (not is_smooth) and params.soften > 3.0:
        sigma = float(params.soften - 3.0) * 0.25
        height = cv2.GaussianBlur(height, (0, 0), sigmaX=sigma, sigmaY=sigma)

    # Spatial gradients via Scharr operator
    gx = cv2.Scharr(height, cv2.CV_32F, 1, 0) / 32.0
    gy = cv2.Scharr(height, cv2.CV_32F, 0, 1) / 32.0

    # Slope amplification tuned to Depth / Strength % and bevel radius
    slope_scale = (float(params.depth_pct) / 100.0) * (radius * 0.65)
    nx = -gx * slope_scale
    ny = -gy * slope_scale
    nz = np.ones_like(nx, dtype=np.float32)
    inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz + 1e-8)
    nx *= inv_len
    ny *= inv_len
    nz *= inv_len

    # Light direction vector (Photoshop convention: 0=right, 90=top, 120=top-left)
    rad_a = math.radians(params.angle)
    rad_alt = math.radians(params.altitude)
    lx = float(math.cos(rad_alt) * math.cos(rad_a))
    ly = float(-math.cos(rad_alt) * math.sin(rad_a))
    lz = float(math.sin(rad_alt))

    dot = nx * lx + ny * ly + nz * lz
    delta = dot - lz

    # Normalize positive/negative delta so illumination remains punchy across altitudes
    hi_norm = np.clip(delta / max(0.32, 1.0 - lz), 0.0, 1.0)
    sh_norm = np.clip(-delta / max(0.32, lz + 0.55), 0.0, 1.0)

    hi_curved = apply_gloss_contour(hi_norm, params.contour)
    sh_curved = apply_gloss_contour(sh_norm, params.contour)

    inner_hi = np.where(inner_active, hi_curved, 0.0).astype(np.float32)
    inner_sh = np.where(inner_active, sh_curved, 0.0).astype(np.float32)
    outer_hi = np.where(outer_active, hi_curved, 0.0).astype(np.float32)
    outer_sh = np.where(outer_active, sh_curved, 0.0).astype(np.float32)

    return BevelMaps(
        inner_highlight=inner_hi,
        inner_shadow=inner_sh,
        outer_highlight=outer_hi,
        outer_shadow=outer_sh,
        inner_active=inner_active,
        outer_active=outer_active,
    )


# ---------------------------------------------------------------------------
# Multi-Band Quantization, Contour Tracing & ASS Emitter
# ---------------------------------------------------------------------------
def _rotate_offset(dx: float, dy: float, frz_deg: float) -> Tuple[float, float]:
    """Rotate 2D screen offset by ASS \\frz (positive = counter-clockwise)."""
    if abs(frz_deg) < 1e-4:
        return dx, dy
    rad = math.radians(-frz_deg)
    c = math.cos(rad)
    s = math.sin(rad)
    return dx * c - dy * s, dx * s + dy * c


def mask_to_ass_path(
    mask: np.ndarray,
    origin_x: float,
    origin_y: float,
    epsilon: float = 1.2,
    min_area: float = 4.0,
    screen_pos: Optional[Tuple[float, float]] = None,
    frz_deg: float = 0.0,
) -> Tuple[str, int]:
    """Trace binary mask to compact ASS \\p2 vector commands (m ... l ...).

    When screen_pos is provided, emits absolute \\p2 screen coordinates
    for \\clip(2, ...) / \\iclip(2, ...), optionally rotated by frz_deg.
    """
    u8 = mask if mask.dtype == np.uint8 else (mask.astype(np.uint8) * 255)
    if not np.any(u8):
        return "", 0

    contours, _ = cv2.findContours(u8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    parts: List[str] = []
    vertex_count = 0

    for cnt in contours:
        if cv2.contourArea(cnt) < min_area:
            continue
        approx = cv2.approxPolyDP(cnt, epsilon, True)
        pts = approx.reshape(-1, 2)
        if len(pts) < 3:
            continue
        coords: List[str] = []
        for idx, (px, py) in enumerate(pts):
            dx = float(px) - origin_x
            dy = float(py) - origin_y
            if screen_pos is not None:
                rdx, rdy = _rotate_offset(dx, dy, frz_deg)
                ix = int(round(screen_pos[0] * SUPERSAMPLE + rdx))
                iy = int(round(screen_pos[1] * SUPERSAMPLE + rdy))
            else:
                ix = int(round(dx))
                iy = int(round(dy))
            if idx == 0:
                coords.append(f"m {ix} {iy}")
            elif idx == 1:
                coords.append(f"l {ix} {iy}")
            else:
                coords.append(f"{ix} {iy}")
        parts.append(" ".join(coords))
        vertex_count += len(pts)

    return " ".join(parts), vertex_count


def quantize_bands(
    intensity_map: np.ndarray,
    num_bands: int,
    max_opacity_pct: float,
) -> List[Tuple[np.ndarray, float]]:
    """Return nested cumulative (mask_u8, incremental_opacity_pct) bands."""
    if max_opacity_pct <= 0.0 or not np.any(intensity_map > 0.05):
        return []
    b = max(1, min(5, int(num_bands)))
    max_op = max(0.0, min(1.0, float(max_opacity_pct) / 100.0))

    if b == 1:
        thresholds = [0.22]
        targets = [max_op]
    else:
        thresholds = np.linspace(0.15, 0.80, b).tolist()
        targets = (np.linspace(0.35, 1.0, b) * max_op).tolist()

    bands: List[Tuple[np.ndarray, float]] = []
    acc = 0.0
    for thresh, target in zip(thresholds, targets):
        band_mask = np.where(intensity_map >= thresh, 255, 0).astype(np.uint8)
        if not np.any(band_mask):
            continue
        inc = (target - acc) / max(1e-6, 1.0 - acc)
        inc = max(0.01, min(1.0, inc))
        acc = target
        bands.append((band_mask, inc * 100.0))
    return bands


def _build_position_tag(line: SubtitleLineSpec, nudge_x: float, nudge_y: float) -> str:
    if line.move is not None:
        m = list(line.move)
        m[0] += nudge_x
        m[1] += nudge_y
        m[2] += nudge_x
        m[3] += nudge_y
        return "\\move(" + ",".join(format_ass_num(v, 2) for v in m) + ")"
    return f"\\pos({format_ass_num(line.pos_x + nudge_x, 2)},{format_ass_num(line.pos_y + nudge_y, 2)})"


def _build_common_anim_tags(line: SubtitleLineSpec) -> str:
    tags = ""
    if abs(line.frz) > 1e-4:
        tags += f"\\frz{format_ass_num(line.frz, 2)}"
    if line.fad is not None:
        tags += f"\\fad({line.fad[0]},{line.fad[1]})"
    return tags


def generate_ass_lines(
    line: SubtitleLineSpec,
    params: BevelParams,
    glyph: Optional[GlyphRenderResult] = None,
    maps: Optional[BevelMaps] = None,
) -> GeneratedAssResult:
    if glyph is None:
        glyph = render_glyph_mask(line, params)
    if maps is None:
        maps = compute_bevel_maps(glyph, params)

    base_layer = int(line.layer or 0)
    pos_x = line.pos_x + params.nudge_x
    pos_y = line.pos_y + params.nudge_y
    pos_tag = _build_position_tag(line, params.nudge_x, params.nudge_y)
    anim_tags = _build_common_anim_tags(line)
    blur_val = format_ass_num(params.soften, 2)
    hi_bgr = hex_to_ass_bgr(params.highlight_color)
    sh_bgr = hex_to_ass_bgr(params.shadow_color)
    base_bgr = hex_to_ass_bgr(line.fill_color)
    out_bgr = hex_to_ass_bgr(line.outline_color)
    eps = max(0.4, float(params.contour_precision))

    use_static_clip = line.move is None
    clip_path = ""
    clip_verts = 0
    if use_static_clip:
        clip_path, clip_verts = mask_to_ass_path(
            glyph.binary_mask,
            glyph.anchor_x,
            glyph.anchor_y,
            epsilon=max(0.4, eps * 0.8),
            min_area=4.0,
            screen_pos=(pos_x, pos_y),
            frz_deg=line.frz,
        )

    out_lines: List[Dict[str, Any]] = []
    total_verts = clip_verts

    def _emit_vector_bands(
        intensity: np.ndarray,
        layer_num: int,
        effect_label: str,
        color_bgr: str,
        max_opacity_pct: float,
        clip_mode: str,  # "clip", "iclip", or "none"
    ) -> None:
        nonlocal total_verts
        bands = quantize_bands(intensity, params.tonal_bands, max_opacity_pct)
        for band_idx, (band_mask, inc_opacity_pct) in enumerate(bands):
            path_str, v_cnt = mask_to_ass_path(
                band_mask,
                glyph.anchor_x,
                glyph.anchor_y,
                epsilon=eps,
                min_area=4.0,
            )
            if not path_str:
                continue
            total_verts += v_cnt
            alpha_tag = opacity_pct_to_ass_alpha(inc_opacity_pct)
            clip_tag = ""
            if use_static_clip and clip_path:
                if clip_mode == "clip":
                    clip_tag = f"\\clip(2,{clip_path})"
                elif clip_mode == "iclip":
                    clip_tag = f"\\iclip(2,{clip_path})"
            vec_reset = "\\fscx100\\fscy100" + ("\\frz0" if abs(line.frz) <= 1e-4 else "")
            tags = (
                f"{{\\an7{pos_tag}{anim_tags}{vec_reset}"
                f"\\bord0\\shad0\\blur{blur_val}"
                f"\\1c{color_bgr}\\1a{alpha_tag}"
                f"{clip_tag}\\p2}}"
            )
            suffix = f"-b{band_idx + 1}" if len(bands) > 1 else ""
            out_lines.append({
                "layer": layer_num,
                "effect": f"{effect_label}{suffix}",
                "text": f"{tags}{path_str}{{\\p0}}",
            })

    # Layer N: Outer Bevel (drawn behind base text)
    if params.style in ("Outer Bevel", "Emboss", "Pillow Emboss"):
        _emit_vector_bands(
            maps.outer_shadow,
            layer_num=base_layer,
            effect_label="bevel-outer-shadow",
            color_bgr=sh_bgr,
            max_opacity_pct=params.shadow_opacity,
            clip_mode="iclip",
        )
        _emit_vector_bands(
            maps.outer_highlight,
            layer_num=base_layer,
            effect_label="bevel-outer-highlight",
            color_bgr=hi_bgr,
            max_opacity_pct=params.highlight_opacity,
            clip_mode="iclip",
        )

    # Layer N: Base Text (Native ASS Text OR Vectorized \p2)
    bord_val = format_ass_num(line.bord, 2)
    shad_val = format_ass_num(line.shad, 2)
    fill_a_tag = f"\\1a{line.fill_alpha}" if line.fill_alpha else ""
    out_a_tag = f"\\3a{line.outline_alpha}" if line.outline_alpha else ""

    if params.vectorize_base:
        base_path, base_verts = mask_to_ass_path(
            glyph.binary_mask,
            glyph.anchor_x,
            glyph.anchor_y,
            epsilon=max(0.4, eps * 0.75),
            min_area=3.0,
        )
        total_verts += base_verts
        vec_reset = "\\fscx100\\fscy100" + ("\\frz0" if abs(line.frz) <= 1e-4 else "")
        base_tags = (
            f"{{\\an7{pos_tag}{anim_tags}{vec_reset}"
            f"\\1c{base_bgr}{fill_a_tag}\\3c{out_bgr}{out_a_tag}"
            f"\\bord{bord_val}\\shad{shad_val}\\p2}}"
        )
        out_lines.append({
            "layer": base_layer,
            "effect": "bevel-base-vec",
            "text": f"{base_tags}{base_path}{{\\p0}}",
        })
    else:
        scale_tags = ""
        if abs(line.fscx - 100.0) > 0.05:
            scale_tags += f"\\fscx{format_ass_num(line.fscx, 1)}"
        if abs(line.fscy - 100.0) > 0.05:
            scale_tags += f"\\fscy{format_ass_num(line.fscy, 1)}"
        fn_tag = f"\\fn{line.font_name}" if line.font_name else ""
        b_tag = "\\b1" if line.bold else "\\b0"
        i_tag = "\\i1" if line.italic else "\\i0"
        base_tags = (
            f"{{\\an{line.an}{pos_tag}{anim_tags}{scale_tags}"
            f"{fn_tag}\\fs{format_ass_num(line.font_size, 1)}{b_tag}{i_tag}"
            f"\\1c{base_bgr}{fill_a_tag}\\3c{out_bgr}{out_a_tag}"
            f"\\bord{bord_val}\\shad{shad_val}}}"
        )
        out_lines.append({
            "layer": base_layer,
            "effect": "bevel-base",
            "text": f"{base_tags}{line.text}",
        })

    # Layer N+1: Inner Shadow Bevel
    if params.style in ("Inner Bevel", "Emboss", "Pillow Emboss"):
        _emit_vector_bands(
            maps.inner_shadow,
            layer_num=base_layer + 1,
            effect_label="bevel-shadow",
            color_bgr=sh_bgr,
            max_opacity_pct=params.shadow_opacity,
            clip_mode="clip",
        )

    # Layer N+2: Inner Highlight Bevel
    if params.style in ("Inner Bevel", "Emboss", "Pillow Emboss"):
        _emit_vector_bands(
            maps.inner_highlight,
            layer_num=base_layer + 2,
            effect_label="bevel-highlight",
            color_bgr=hi_bgr,
            max_opacity_pct=params.highlight_opacity,
            clip_mode="clip",
        )

    return GeneratedAssResult(
        lines=out_lines,
        vertex_count=total_verts,
        glyph=glyph,
        maps=maps,
    )


def format_dialogue_line(
    entry: Dict[str, Any],
    line: SubtitleLineSpec,
) -> str:
    layer = int(entry.get("layer", 0))
    start = format_ass_time(line.start_time)
    end = format_ass_time(line.end_time)
    style = line.style_name or "Default"
    actor = line.actor or ""
    effect = str(entry.get("effect", ""))
    text = str(entry.get("text", ""))
    return f"Dialogue: {layer},{start},{end},{style},{actor},0,0,0,{effect},{text}"


# ---------------------------------------------------------------------------
# Live Preview Compositor
# ---------------------------------------------------------------------------
def _make_background(
    width: int,
    height: int,
    bg_mode: str,
    video_frame: Optional[Image.Image] = None,
    line: Optional[SubtitleLineSpec] = None,
    glyph: Optional[GlyphRenderResult] = None,
) -> np.ndarray:
    if bg_mode == "Video Frame" and video_frame is not None and line is not None and glyph is not None:
        vw, vh = video_frame.size
        # Crop region centered on anchor relative to \pos(x, y)
        crop_w = max(8, width / float(SUPERSAMPLE))
        crop_h = max(8, height / float(SUPERSAMPLE))
        cx0 = line.pos_x - (glyph.anchor_x / float(SUPERSAMPLE))
        cy0 = line.pos_y - (glyph.anchor_y / float(SUPERSAMPLE))
        # Pad video frame if crop extends outside frame edges
        bg_canvas = Image.new("RGB", (width, height), (22, 24, 29))
        src_x0 = int(round(max(0.0, cx0)))
        src_y0 = int(round(max(0.0, cy0)))
        src_x1 = int(round(min(float(vw), cx0 + crop_w)))
        src_y1 = int(round(min(float(vh), cy0 + crop_h)))
        if src_x1 > src_x0 and src_y1 > src_y0:
            crop = video_frame.crop((src_x0, src_y0, src_x1, src_y1))
            dst_x = int(round((src_x0 - cx0) * SUPERSAMPLE))
            dst_y = int(round((src_y0 - cy0) * SUPERSAMPLE))
            dst_w = max(1, int(round((src_x1 - src_x0) * SUPERSAMPLE)))
            dst_h = max(1, int(round((src_y1 - src_y0) * SUPERSAMPLE)))
            crop_resized = crop.resize((dst_w, dst_h), Image.BILINEAR)
            bg_canvas.paste(crop_resized, (dst_x, dst_y))
        return np.array(bg_canvas, dtype=np.float32)

    if bg_mode == "Checkerboard":
        tile = 20
        yy, xx = np.indices((height, width))
        checker = ((yy // tile) + (xx // tile)) % 2
        arr = np.empty((height, width, 3), dtype=np.float32)
        arr[checker == 0] = (46.0, 46.0, 48.0)
        arr[checker == 1] = (68.0, 68.0, 72.0)
        return arr

    # Default: Dark Grid
    arr = np.full((height, width, 3), (26.0, 28.0, 34.0), dtype=np.float32)
    step = 32
    arr[::step, :, :] = (42.0, 46.0, 56.0)
    arr[:, ::step, :] = (42.0, 46.0, 56.0)
    return arr


def _blend_layer(canvas: np.ndarray, color_rgb: Tuple[int, int, int], alpha_map: np.ndarray) -> None:
    a = np.clip(alpha_map, 0.0, 1.0)[..., None]
    col = np.array(color_rgb, dtype=np.float32)[None, None, :]
    canvas *= (1.0 - a)
    canvas += col * a


def render_preview_image(
    line: SubtitleLineSpec,
    params: BevelParams,
    glyph: GlyphRenderResult,
    maps: BevelMaps,
    bg_mode: str = "Dark Grid",
    video_frame: Optional[Image.Image] = None,
) -> Image.Image:
    h, w = glyph.alpha.shape
    canvas = _make_background(w, h, bg_mode, video_frame=video_frame, line=line, glyph=glyph)

    hi_rgb = hex_to_rgb(params.highlight_color)
    sh_rgb = hex_to_rgb(params.shadow_color)
    fill_rgb = hex_to_rgb(line.fill_color)
    out_rgb = hex_to_rgb(line.outline_color)
    blur_sigma = max(0.0, float(params.soften) * 0.45)

    def _soften(arr: np.ndarray) -> np.ndarray:
        if blur_sigma > 0.15 and np.any(arr > 0):
            return cv2.GaussianBlur(arr, (0, 0), sigmaX=blur_sigma, sigmaY=blur_sigma)
        return arr

    # 1. Outer Bevel behind base text
    if params.style in ("Outer Bevel", "Emboss", "Pillow Emboss"):
        outer_sh_a = _soften(maps.outer_shadow * (params.shadow_opacity / 100.0))
        outer_hi_a = _soften(maps.outer_highlight * (params.highlight_opacity / 100.0))
        inv_text = 1.0 - (glyph.alpha.astype(np.float32) / 255.0)
        _blend_layer(canvas, sh_rgb, outer_sh_a * inv_text)
        _blend_layer(canvas, hi_rgb, outer_hi_a * inv_text)

    # 2. Optional outline around base text
    text_alpha = glyph.alpha.astype(np.float32) / 255.0
    if line.bord > 0.05:
        k_rad = max(1, int(round(line.bord * SUPERSAMPLE)))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_rad * 2 + 1, k_rad * 2 + 1))
        dilated = cv2.dilate(glyph.alpha, kernel)
        _blend_layer(canvas, out_rgb, dilated.astype(np.float32) / 255.0)

    # 3. Base Text Fill
    _blend_layer(canvas, fill_rgb, text_alpha)

    # 4. Inner Shadow & Highlight clipped to antialiased text silhouette
    if params.style in ("Inner Bevel", "Emboss", "Pillow Emboss"):
        inner_sh_a = _soften(maps.inner_shadow * (params.shadow_opacity / 100.0)) * text_alpha
        inner_hi_a = _soften(maps.inner_highlight * (params.highlight_opacity / 100.0)) * text_alpha
        _blend_layer(canvas, sh_rgb, inner_sh_a)
        _blend_layer(canvas, hi_rgb, inner_hi_a)

    img = Image.fromarray(np.clip(canvas, 0, 255).astype(np.uint8), mode="RGB")
    if abs(line.frz) > 0.1:
        img = img.rotate(line.frz, resample=Image.BICUBIC, expand=True, fillcolor=(26, 28, 34))
    return img


# ---------------------------------------------------------------------------
# Headless Payload Processing & Self-Test
# ---------------------------------------------------------------------------
def process_aegisub_payload(
    payload: Dict[str, Any],
    params: BevelParams,
    process_all: bool = True,
) -> Dict[str, Any]:
    prx = int(payload.get("play_res_x") or 1920)
    pry = int(payload.get("play_res_y") or 1080)
    raw_lines = payload.get("lines") or []
    if not raw_lines and isinstance(payload.get("active_line"), dict):
        raw_lines = [payload["active_line"]]
    if not process_all and raw_lines:
        raw_lines = [raw_lines[0]]

    results = []
    for raw in raw_lines:
        spec = SubtitleLineSpec.from_payload_dict(raw, play_res_x=prx, play_res_y=pry)
        gen = generate_ass_lines(spec, params)
        results.append({
            "line_index": spec.line_index,
            "generated_lines": gen.lines,
            "vertex_count": gen.vertex_count,
        })
    return {
        "applied": True,
        "raqm": raqm_available(),
        "results": results,
    }


def run_self_test(report_path: Optional[str] = None) -> int:
    report: Dict[str, Any] = {
        "ok": False,
        "raqm": raqm_available(),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "checks": {},
        "errors": [],
    }

    try:
        assert report["raqm"], "PIL.features.check('raqm') is False (Arabic cursive shaping unavailable)"
        report["checks"]["raqm"] = True

        test_cases = [
            ("arabic_harakat", "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ"),
            ("latin_title", "BEVEL 3D"),
        ]
        for label, txt in test_cases:
            for style in STYLES:
                spec = SubtitleLineSpec(
                    text=txt,
                    layer=0,
                    font_size=72,
                    bold=True,
                    fill_color="#3A86FF",
                    an=5,
                    pos_x=960,
                    pos_y=540,
                )
                params = BevelParams(style=style, size_px=5, tonal_bands=3)
                gen = generate_ass_lines(spec, params)
                assert len(gen.lines) >= 2, f"{label}/{style}: expected >= 2 ASS lines, got {len(gen.lines)}"
                joined = "\n".join(item["text"] for item in gen.lines)
                assert "\\p2" in joined, f"{label}/{style}: missing \\p2 vector drawing"
                if style == "Inner Bevel":
                    assert "\\clip(2," in joined, f"{label}/{style}: missing \\clip(2,)"
                elif style == "Outer Bevel":
                    assert "\\iclip(2," in joined, f"{label}/{style}: missing \\iclip(2,)"
                report["checks"][f"{label}:{style}"] = {
                    "lines": len(gen.lines),
                    "vertices": gen.vertex_count,
                    "raqm_used": gen.glyph.raqm_enabled,
                }

        report["ok"] = True
    except Exception as exc:
        report["errors"].append(str(exc))

    report_json = json.dumps(report, ensure_ascii=False, indent=2)
    if report_path:
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(report_json, encoding="utf-8")
    try:
        print(report_json)
    except Exception:
        pass
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Dark Photoshop-Inspired Tkinter Studio GUI
# ---------------------------------------------------------------------------
class LightDialCanvas:
    """Interactive circular 360° Lighting Angle & Altitude Dial."""

    def __init__(self, parent: Any, size: int = 168, angle: float = 120.0, altitude: float = 30.0, on_change=None):
        import tkinter as tk

        self._tk = tk
        self.size = size
        self.cx = size / 2.0
        self.cy = size / 2.0
        self.radius = (size / 2.0) - 16.0
        self.angle = float(angle) % 360.0
        self.altitude = max(0.0, min(90.0, float(altitude)))
        self.on_change = on_change

        self.canvas = tk.Canvas(
            parent,
            width=size,
            height=size,
            bg="#252526",
            highlightthickness=0,
            cursor="crosshair",
        )
        self.canvas.bind("<Button-1>", self._handle_pointer)
        self.canvas.bind("<B1-Motion>", self._handle_pointer)
        self.redraw()

    def set_values(self, angle: float, altitude: float) -> None:
        self.angle = float(angle) % 360.0
        self.altitude = max(0.0, min(90.0, float(altitude)))
        self.redraw()

    def _handle_pointer(self, event: Any) -> None:
        dx = float(event.x) - self.cx
        dy = float(event.y) - self.cy
        dist = math.hypot(dx, dy)
        angle = math.degrees(math.atan2(-dy, dx)) % 360.0
        altitude = max(0.0, min(90.0, 90.0 * (1.0 - min(dist, self.radius) / self.radius)))
        self.angle = round(angle, 1)
        self.altitude = round(altitude, 1)
        self.redraw()
        if self.on_change:
            self.on_change(self.angle, self.altitude)

    def redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        cx, cy, r = self.cx, self.cy, self.radius

        # Outer sphere backdrop
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#1b1d21", outline="#52565e", width=2)
        # Altitude rings (30° and 60°)
        for alt in (30.0, 60.0):
            rr = r * (1.0 - alt / 90.0)
            c.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline="#353942", dash=(2, 3))
        # Crosshair axes
        c.create_line(cx - r, cy, cx + r, cy, fill="#353942")
        c.create_line(cx, cy - r, cx, cy + r, fill="#353942")

        # Light vector dot
        rad = math.radians(self.angle)
        lr = r * (1.0 - self.altitude / 90.0)
        dx = cx + lr * math.cos(rad)
        dy = cy - lr * math.sin(rad)

        c.create_line(cx, cy, dx, dy, fill="#63a4ff", width=2)
        # Soft glow ring around light dot
        c.create_oval(dx - 9, dy - 9, dx + 9, dy + 9, outline="#3a7bd5", width=1)
        c.create_oval(dx - 5, dy - 5, dx + 5, dy + 5, fill="#ffd166", outline="#ffffff", width=1.5)
        # Center pivot
        c.create_oval(cx - 2.5, cy - 2.5, cx + 2.5, cy + 2.5, fill="#9aa0a6", outline="")

        # Cardinal angle labels
        c.create_text(cx + r + 8, cy, text="0°", fill="#8e949e", font=("TkDefaultFont", 7))
        c.create_text(cx, cy - r - 8, text="90°", fill="#8e949e", font=("TkDefaultFont", 7))
        c.create_text(cx - r - 10, cy, text="180°", fill="#8e949e", font=("TkDefaultFont", 7))
        c.create_text(cx, cy + r + 8, text="270°", fill="#8e949e", font=("TkDefaultFont", 7))


class BevelStudioApp:
    """Dual-mode Dark Photoshop-style Tkinter Studio."""

    BG_DARK = "#1e1e1e"
    BG_PANEL = "#252526"
    BG_INPUT = "#333337"
    FG_TEXT = "#e6e6e6"
    FG_MUTED = "#a6adb8"
    ACCENT = "#0e639c"
    ACCENT_HOVER = "#1177bb"

    def __init__(self, payload: Optional[Dict[str, Any]] = None) -> None:
        import tkinter as tk
        from tkinter import colorchooser, filedialog, messagebox, ttk
        from PIL import ImageTk

        self.tk = tk
        self.ttk = ttk
        self.colorchooser = colorchooser
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.ImageTk = ImageTk

        self.payload = payload
        self.aegisub_mode = payload is not None
        self.cfg = load_config()
        self.applied = False
        self._after_id: Optional[str] = None
        self._photo_ref: Any = None
        self._last_result: Optional[GeneratedAssResult] = None
        self._video_frame: Optional[Image.Image] = None
        self._syncing_light = False

        # Determine initial subtitle line spec
        if self.aegisub_mode and self.payload:
            prx = int(self.payload.get("play_res_x") or 1920)
            pry = int(self.payload.get("play_res_y") or 1080)
            raw_lines = self.payload.get("lines") or []
            active_raw = raw_lines[0] if raw_lines else (self.payload.get("active_line") or {})
            self.active_line = SubtitleLineSpec.from_payload_dict(active_raw, play_res_x=prx, play_res_y=pry)
            self.all_raw_lines = raw_lines if raw_lines else [active_raw]
            vpath = str(self.payload.get("video_file") or "")
            vframe_idx = self.payload.get("video_position")
            vtime_ms = float(self.payload.get("video_time_ms") or self.active_line.start_time or 0.0)
            if vpath:
                self._video_frame = extract_video_frame(
                    vpath,
                    time_ms=vtime_ms,
                    frame_index=int(vframe_idx) if vframe_idx is not None else None,
                )
        else:
            prx = int(self._cfg_val("standalone_play_res_x"))
            pry = int(self._cfg_val("standalone_play_res_y"))
            self.active_line = SubtitleLineSpec(
                text=str(self._cfg_val("standalone_text")),
                layer=0,
                start_time=0,
                end_time=5000,
                style_name="Default",
                font_name=str(self._cfg_val("standalone_font")),
                font_size=float(self._cfg_val("standalone_fs")),
                bold=bool(self._cfg_val("standalone_bold")),
                italic=bool(self._cfg_val("standalone_italic")),
                fill_color=str(self._cfg_val("standalone_fill")),
                an=5,
                pos_x=prx / 2.0,
                pos_y=pry / 2.0,
                play_res_x=prx,
                play_res_y=pry,
            )
            self.all_raw_lines = []

        self.root = tk.Tk()
        mode_tag = "Aegisub Mode" if self.aegisub_mode else "Standalone"
        self.root.title(f"3D Bevel & Emboss Studio — {mode_tag}")
        self.root.geometry("1160x760")
        self.root.minsize(920, 620)
        self.root.configure(bg=self.BG_DARK)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._setup_styles()
        self._init_vars()
        self._build_ui()
        self._schedule_render(immediate=True)

    def _cfg_val(self, key: str) -> Any:
        return self.cfg.get(key, DEFAULT_SETTINGS[key])

    def _setup_styles(self) -> None:
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", background=self.BG_PANEL, foreground=self.FG_TEXT, fieldbackground=self.BG_INPUT)
        style.configure("TFrame", background=self.BG_PANEL)
        style.configure("Dark.TFrame", background=self.BG_DARK)
        style.configure("TLabel", background=self.BG_PANEL, foreground=self.FG_TEXT)
        style.configure("Muted.TLabel", background=self.BG_PANEL, foreground=self.FG_MUTED)
        style.configure("Header.TLabel", background=self.BG_PANEL, foreground="#7cc4ff", font=("TkDefaultFont", 9, "bold"))
        style.configure("TLabelframe", background=self.BG_PANEL, foreground="#7cc4ff", bordercolor="#3e3e42")
        style.configure("TLabelframe.Label", background=self.BG_PANEL, foreground="#7cc4ff", font=("TkDefaultFont", 9, "bold"))
        style.configure("TButton", background="#3a3d41", foreground=self.FG_TEXT, padding=(8, 4))
        style.map("TButton", background=[("active", "#4b4f54")])
        style.configure("Primary.TButton", background=self.ACCENT, foreground="#ffffff", font=("TkDefaultFont", 9, "bold"), padding=(12, 6))
        style.map("Primary.TButton", background=[("active", self.ACCENT_HOVER)])
        style.configure("TCheckbutton", background=self.BG_PANEL, foreground=self.FG_TEXT)
        style.map("TCheckbutton", background=[("active", self.BG_PANEL)])
        style.configure("TCombobox", fieldbackground=self.BG_INPUT, background="#3e3e42", foreground=self.FG_TEXT)
        style.configure("TSpinbox", fieldbackground=self.BG_INPUT, background="#3e3e42", foreground=self.FG_TEXT)
        style.configure("Horizontal.TScale", background=self.BG_PANEL, troughcolor="#1a1a1d")

    def _init_vars(self) -> None:
        tk = self.tk
        default_bg = "Video Frame" if self._video_frame is not None else str(self._cfg_val("preview_bg"))
        if default_bg not in PREVIEW_BACKGROUNDS or (default_bg == "Video Frame" and self._video_frame is None):
            default_bg = "Dark Grid"

        self.var_bg = tk.StringVar(value=default_bg)
        self.var_zoom = tk.StringVar(value=str(self._cfg_val("preview_zoom")))
        self.var_font = tk.StringVar(value=self.active_line.font_name or "")
        saved_custom_font = str(self._cfg_val("custom_font_path") or "")
        initial_font_path = self.active_line.font_path or ""
        if not initial_font_path and not self.aegisub_mode and saved_custom_font and os.path.isfile(saved_custom_font):
            initial_font_path = saved_custom_font
        self.var_font_path = tk.StringVar(value=initial_font_path)
        self.var_fs = tk.DoubleVar(value=float(self.active_line.font_size))
        self.var_bold = tk.BooleanVar(value=bool(self.active_line.bold))
        self.var_italic = tk.BooleanVar(value=bool(self.active_line.italic))
        self.var_fill = tk.StringVar(value=normalize_hex_color(self.active_line.fill_color, "#3A86FF"))
        self.var_prx = tk.IntVar(value=int(self.active_line.play_res_x))
        self.var_pry = tk.IntVar(value=int(self.active_line.play_res_y))

        self.var_style = tk.StringVar(value=str(self._cfg_val("style")))
        self.var_technique = tk.StringVar(value=str(self._cfg_val("technique")))
        self.var_direction = tk.StringVar(value=str(self._cfg_val("direction")))
        self.var_size_px = tk.IntVar(value=int(self._cfg_val("size_px")))
        self.var_depth_pct = tk.IntVar(value=int(self._cfg_val("depth_pct")))
        self.var_soften = tk.DoubleVar(value=float(self._cfg_val("soften")))

        self.var_angle = tk.DoubleVar(value=float(self._cfg_val("angle")))
        self.var_altitude = tk.DoubleVar(value=float(self._cfg_val("altitude")))
        self.var_contour = tk.StringVar(value=str(self._cfg_val("contour")))
        self.var_hi_color = tk.StringVar(value=normalize_hex_color(str(self._cfg_val("highlight_color")), "#FFFFFF"))
        self.var_hi_opacity = tk.IntVar(value=int(self._cfg_val("highlight_opacity")))
        self.var_sh_color = tk.StringVar(value=normalize_hex_color(str(self._cfg_val("shadow_color")), "#000000"))
        self.var_sh_opacity = tk.IntVar(value=int(self._cfg_val("shadow_opacity")))

        self.var_bands = tk.IntVar(value=int(self._cfg_val("tonal_bands")))
        self.var_precision = tk.DoubleVar(value=float(self._cfg_val("contour_precision")))
        self.var_nudge_x = tk.DoubleVar(value=float(self._cfg_val("nudge_x")))
        self.var_nudge_y = tk.DoubleVar(value=float(self._cfg_val("nudge_y")))
        self.var_vectorize_base = tk.BooleanVar(value=bool(self._cfg_val("vectorize_base")))
        self.var_batch_all = tk.BooleanVar(value=True)
        self.var_status = tk.StringVar(value="")

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk

        main_pane = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        # ---- Left Panel: Live Preview Canvas + 360° Light Dial ----
        left_frame = ttk.Frame(main_pane)
        main_pane.add(left_frame, weight=3)

        top_bar = ttk.Frame(left_frame)
        top_bar.pack(fill=tk.X, padx=6, pady=(6, 4))

        ttk.Label(top_bar, text="Background:").pack(side=tk.LEFT, padx=(0, 4))
        bg_cb = ttk.Combobox(top_bar, textvariable=self.var_bg, values=PREVIEW_BACKGROUNDS, state="readonly", width=13)
        bg_cb.pack(side=tk.LEFT, padx=(0, 12))
        bg_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_render())

        ttk.Label(top_bar, text="Zoom:").pack(side=tk.LEFT, padx=(0, 4))
        zm_cb = ttk.Combobox(top_bar, textvariable=self.var_zoom, values=PREVIEW_ZOOMS, state="readonly", width=7)
        zm_cb.pack(side=tk.LEFT, padx=(0, 12))
        zm_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_render())

        self.lbl_stats = ttk.Label(top_bar, text="Initializing...", style="Muted.TLabel")
        self.lbl_stats.pack(side=tk.RIGHT)

        self.preview_canvas = tk.Canvas(left_frame, bg="#181a1f", highlightthickness=1, highlightbackground="#3e3e42")
        self.preview_canvas.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)
        self.preview_canvas.bind("<Configure>", lambda _e: self._schedule_render())

        # Bottom-left bar: Interactive 360° Lighting Angle & Altitude Dial
        dial_frame = ttk.LabelFrame(left_frame, text="Interactive 360° Lighting Dial")
        dial_frame.pack(fill=tk.X, padx=6, pady=(4, 6))

        dial_inner = ttk.Frame(dial_frame)
        dial_inner.pack(fill=tk.X, padx=8, pady=6)

        self.light_dial = LightDialCanvas(
            dial_inner,
            size=156,
            angle=self.var_angle.get(),
            altitude=self.var_altitude.get(),
            on_change=self._on_dial_change,
        )
        self.light_dial.canvas.pack(side=tk.LEFT, padx=(4, 14))

        dial_info = ttk.Frame(dial_inner)
        dial_info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.lbl_dial_readout = ttk.Label(dial_info, text="", font=("TkDefaultFont", 10, "bold"))
        self.lbl_dial_readout.pack(anchor=tk.W, pady=(16, 4))
        self._update_dial_readout()
        ttk.Label(
            dial_info,
            text="Drag the light dot to steer global illumination.\n• Outer ring = 0° altitude (grazing light)\n• Center = 90° altitude (overhead light)\n• Syncs live with Angle & Altitude entries.",
            style="Muted.TLabel",
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 6))
        raqm_txt = "Raqm / HarfBuzz: ENABLED (Arabic RTL ready)" if raqm_available() else "Raqm / HarfBuzz: NOT DETECTED (Arabic shaping limited)"
        raqm_col = "#66d98e" if raqm_available() else "#ff7b72"
        tk.Label(dial_info, text=raqm_txt, bg=self.BG_PANEL, fg=raqm_col, font=("TkDefaultFont", 8, "bold")).pack(anchor=tk.W, pady=(4, 0))

        # ---- Right Panel: Scrollable Photoshop-Style Controls ----
        right_outer = ttk.Frame(main_pane, width=410)
        main_pane.add(right_outer, weight=1)

        ctrl_canvas = tk.Canvas(right_outer, bg=self.BG_PANEL, highlightthickness=0, width=400)
        ctrl_scroll = ttk.Scrollbar(right_outer, orient=tk.VERTICAL, command=ctrl_canvas.yview)
        self.ctrl_frame = ttk.Frame(ctrl_canvas)
        self.ctrl_frame.bind(
            "<Configure>",
            lambda _e: ctrl_canvas.configure(scrollregion=ctrl_canvas.bbox("all")),
        )
        ctrl_window = ctrl_canvas.create_window((0, 0), window=self.ctrl_frame, anchor=tk.NW)
        ctrl_canvas.bind(
            "<Configure>",
            lambda e: ctrl_canvas.itemconfigure(ctrl_window, width=e.width),
        )
        ctrl_canvas.configure(yscrollcommand=ctrl_scroll.set)
        ctrl_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ctrl_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Mouse wheel scrolling
        def _on_wheel(ev: Any) -> None:
            delta = -1 * (ev.delta // 120) if ev.delta else (1 if ev.num == 5 else -1)
            ctrl_canvas.yview_scroll(delta, "units")

        ctrl_canvas.bind_all("<MouseWheel>", _on_wheel)
        ctrl_canvas.bind_all("<Button-4>", _on_wheel)
        ctrl_canvas.bind_all("<Button-5>", _on_wheel)

        cf = self.ctrl_frame

        # Section 1: Text & Font
        sec_text = ttk.LabelFrame(cf, text="Text & Font")
        sec_text.pack(fill=tk.X, padx=8, pady=(6, 4))

        self.txt_input = tk.Text(
            sec_text,
            height=3,
            bg=self.BG_INPUT,
            fg=self.FG_TEXT,
            insertbackground=self.FG_TEXT,
            relief=tk.FLAT,
            wrap=tk.WORD,
            font=("TkDefaultFont", 11),
        )
        self.txt_input.insert("1.0", self.active_line.text.replace("\\N", "\n"))
        self.txt_input.pack(fill=tk.X, padx=6, pady=(6, 4))
        self.txt_input.bind("<KeyRelease>", lambda _e: self._schedule_render())

        f_row = ttk.Frame(sec_text)
        f_row.pack(fill=tk.X, padx=6, pady=2)
        ttk.Label(f_row, text="Font:", width=6).pack(side=tk.LEFT)
        families = list_font_families()
        self.font_cb = ttk.Combobox(f_row, textvariable=self.var_font, values=families)
        self.font_cb.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        self.font_cb.bind("<<ComboboxSelected>>", lambda _e: (self.var_font_path.set(""), self._schedule_render()))
        self.font_cb.bind("<Return>", lambda _e: (self.var_font_path.set(""), self._schedule_render()))
        ttk.Button(f_row, text="Browse Font...", command=self._browse_font, width=13).pack(side=tk.RIGHT)

        fs_row = ttk.Frame(sec_text)
        fs_row.pack(fill=tk.X, padx=6, pady=3)
        ttk.Label(fs_row, text="Size:", width=6).pack(side=tk.LEFT)
        fs_sp = ttk.Spinbox(fs_row, from_=6, to=1000, increment=2, textvariable=self.var_fs, width=6, command=self._schedule_render)
        fs_sp.pack(side=tk.LEFT, padx=(0, 8))
        fs_sp.bind("<Return>", lambda _e: self._schedule_render())
        ttk.Checkbutton(fs_row, text="Bold", variable=self.var_bold, command=self._schedule_render).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(fs_row, text="Italic", variable=self.var_italic, command=self._schedule_render).pack(side=tk.LEFT, padx=(0, 8))
        self.btn_fill = tk.Button(fs_row, text="Fill", width=5, relief=tk.FLAT, bg=self.var_fill.get(), fg=self._contrast_fg(self.var_fill.get()), command=lambda: self._pick_color(self.var_fill, self.btn_fill))
        self.btn_fill.pack(side=tk.RIGHT)

        if not self.aegisub_mode:
            res_row = ttk.Frame(sec_text)
            res_row.pack(fill=tk.X, padx=6, pady=(2, 6))
            ttk.Label(res_row, text="PlayRes:").pack(side=tk.LEFT, padx=(0, 4))
            ttk.Spinbox(res_row, from_=320, to=7680, increment=10, textvariable=self.var_prx, width=6, command=self._schedule_render).pack(side=tk.LEFT, padx=(0, 4))
            ttk.Label(res_row, text="×").pack(side=tk.LEFT, padx=(0, 4))
            ttk.Spinbox(res_row, from_=240, to=4320, increment=10, textvariable=self.var_pry, width=6, command=self._schedule_render).pack(side=tk.LEFT)

        # Section 2: Structure
        sec_struct = ttk.LabelFrame(cf, text="Structure")
        sec_struct.pack(fill=tk.X, padx=8, pady=4)

        self._add_combo_row(sec_struct, "Style:", self.var_style, STYLES)
        self._add_combo_row(sec_struct, "Technique:", self.var_technique, TECHNIQUES)
        self._add_combo_row(sec_struct, "Direction:", self.var_direction, DIRECTIONS)
        self._add_slider_row(sec_struct, "Size (px):", self.var_size_px, 1, 30, 1, is_int=True)
        self._add_slider_row(sec_struct, "Depth (%):", self.var_depth_pct, 10, 500, 5, is_int=True)
        self._add_slider_row(sec_struct, "Soften (\\blur):", self.var_soften, 0.0, 10.0, 0.1, is_int=False)

        # Section 3: Shading & Lighting
        sec_shade = ttk.LabelFrame(cf, text="Shading & Lighting")
        sec_shade.pack(fill=tk.X, padx=8, pady=4)

        ang_row = ttk.Frame(sec_shade)
        ang_row.pack(fill=tk.X, padx=6, pady=3)
        ttk.Label(ang_row, text="Angle (°):").pack(side=tk.LEFT, padx=(0, 4))
        sp_ang = ttk.Spinbox(ang_row, from_=0, to=360, increment=5, textvariable=self.var_angle, width=7, command=self._on_angle_entry)
        sp_ang.pack(side=tk.LEFT, padx=(0, 12))
        sp_ang.bind("<Return>", lambda _e: self._on_angle_entry())
        sp_ang.bind("<FocusOut>", lambda _e: self._on_angle_entry())

        ttk.Label(ang_row, text="Altitude (°):").pack(side=tk.LEFT, padx=(0, 4))
        sp_alt = ttk.Spinbox(ang_row, from_=0, to=90, increment=5, textvariable=self.var_altitude, width=6, command=self._on_angle_entry)
        sp_alt.pack(side=tk.LEFT)
        sp_alt.bind("<Return>", lambda _e: self._on_angle_entry())
        sp_alt.bind("<FocusOut>", lambda _e: self._on_angle_entry())

        self._add_combo_row(sec_shade, "Gloss Contour:", self.var_contour, CONTOURS)

        hi_col_row = ttk.Frame(sec_shade)
        hi_col_row.pack(fill=tk.X, padx=6, pady=(4, 0))
        ttk.Label(hi_col_row, text="Highlight Mode Color:").pack(side=tk.LEFT)
        self.btn_hi = tk.Button(hi_col_row, text=self.var_hi_color.get(), width=9, relief=tk.FLAT, bg=self.var_hi_color.get(), fg=self._contrast_fg(self.var_hi_color.get()), command=lambda: self._pick_color(self.var_hi_color, self.btn_hi, show_hex=True))
        self.btn_hi.pack(side=tk.RIGHT)
        self._add_slider_row(sec_shade, "Highlight (%):", self.var_hi_opacity, 0, 100, 1, is_int=True)

        sh_col_row = ttk.Frame(sec_shade)
        sh_col_row.pack(fill=tk.X, padx=6, pady=(4, 0))
        ttk.Label(sh_col_row, text="Shadow Mode Color:").pack(side=tk.LEFT)
        self.btn_sh = tk.Button(sh_col_row, text=self.var_sh_color.get(), width=9, relief=tk.FLAT, bg=self.var_sh_color.get(), fg=self._contrast_fg(self.var_sh_color.get()), command=lambda: self._pick_color(self.var_sh_color, self.btn_sh, show_hex=True))
        self.btn_sh.pack(side=tk.RIGHT)
        self._add_slider_row(sec_shade, "Shadow (%):", self.var_sh_opacity, 0, 100, 1, is_int=True)

        # Section 4: ASS Output Options
        sec_out = ttk.LabelFrame(cf, text="ASS Output Options")
        sec_out.pack(fill=tk.X, padx=8, pady=4)

        self._add_slider_row(sec_out, "Tonal Bands:", self.var_bands, 1, 5, 1, is_int=True)
        self._add_slider_row(sec_out, "Contour Prec.:", self.var_precision, 0.4, 3.0, 0.1, is_int=False)

        nudge_row = ttk.Frame(sec_out)
        nudge_row.pack(fill=tk.X, padx=6, pady=3)
        ttk.Label(nudge_row, text="Nudge X (px):").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Spinbox(nudge_row, from_=-10.0, to=10.0, increment=0.5, textvariable=self.var_nudge_x, width=6, command=self._schedule_render).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(nudge_row, text="Y (px):").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Spinbox(nudge_row, from_=-10.0, to=10.0, increment=0.5, textvariable=self.var_nudge_y, width=6, command=self._schedule_render).pack(side=tk.LEFT)

        ttk.Checkbutton(
            sec_out,
            text="Vectorize Base Layer (\\p2 font-independent)",
            variable=self.var_vectorize_base,
            command=self._schedule_render,
        ).pack(anchor=tk.W, padx=6, pady=(2, 4))

        if self.aegisub_mode and len(self.all_raw_lines) > 1:
            ttk.Checkbutton(
                sec_out,
                text=f"Apply to all {len(self.all_raw_lines)} selected lines",
                variable=self.var_batch_all,
            ).pack(anchor=tk.W, padx=6, pady=(0, 6))

        # ---- Bottom Action Bar (fixed beneath right panel) ----
        action_bar = ttk.Frame(self.root)
        action_bar.pack(fill=tk.X, padx=10, pady=(0, 8))

        ttk.Label(action_bar, textvariable=self.var_status, style="Muted.TLabel").pack(side=tk.LEFT, padx=(4, 8))

        if self.aegisub_mode:
            ttk.Button(action_bar, text="Cancel", command=self._on_close).pack(side=tk.RIGHT, padx=(6, 0))
            ttk.Button(action_bar, text="Apply to Aegisub", style="Primary.TButton", command=self._on_apply_aegisub).pack(side=tk.RIGHT)
        else:
            ttk.Button(action_bar, text="Reset Defaults", command=self._on_reset_defaults).pack(side=tk.RIGHT, padx=(6, 0))
            ttk.Button(action_bar, text="Copy ASS Lines to Clipboard", style="Primary.TButton", command=self._on_copy_clipboard).pack(side=tk.RIGHT)

    def _add_combo_row(self, parent: Any, label: str, var: Any, values: Sequence[str]) -> None:
        row = self.ttk.Frame(parent)
        row.pack(fill=self.tk.X, padx=6, pady=2)
        self.ttk.Label(row, text=label, width=13).pack(side=self.tk.LEFT)
        cb = self.ttk.Combobox(row, textvariable=var, values=values, state="readonly")
        cb.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True)
        cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_render())

    def _add_slider_row(self, parent: Any, label: str, var: Any, vmin: float, vmax: float, step: float, is_int: bool) -> None:
        row = self.ttk.Frame(parent)
        row.pack(fill=self.tk.X, padx=6, pady=2)
        self.ttk.Label(row, text=label, width=13).pack(side=self.tk.LEFT)
        val_lbl = self.ttk.Label(row, width=5, anchor=self.tk.E)
        val_lbl.pack(side=self.tk.RIGHT)

        def _update_lbl() -> None:
            v = var.get()
            val_lbl.configure(text=f"{int(round(v))}" if is_int else f"{float(v):.1f}")

        def _on_move(raw_val: str) -> None:
            num = float(raw_val)
            snapped = round(num / step) * step
            var.set(int(round(snapped)) if is_int else round(snapped, 2))
            _update_lbl()
            self._schedule_render()

        _update_lbl()
        scale = self.ttk.Scale(row, from_=vmin, to=vmax, orient=self.tk.HORIZONTAL, variable=var, command=_on_move)
        scale.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True, padx=(0, 6))

    @staticmethod
    def _contrast_fg(hex_col: str) -> str:
        r, g, b = hex_to_rgb(hex_col)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        return "#111111" if lum > 140 else "#ffffff"

    def _pick_color(self, var: Any, button: Any, show_hex: bool = False) -> None:
        _, chosen = self.colorchooser.askcolor(color=var.get(), parent=self.root)
        if chosen:
            norm = normalize_hex_color(chosen, var.get())
            var.set(norm)
            button.configure(bg=norm, fg=self._contrast_fg(norm))
            if show_hex:
                button.configure(text=norm)
            self._schedule_render()

    def _browse_font(self) -> None:
        current = self.var_font_path.get().strip() or str(self.cfg.get("custom_font_path") or "")
        initial_dir = str(Path(current).parent) if current and Path(current).parent.is_dir() else ""
        kwargs: Dict[str, Any] = {
            "parent": self.root,
            "title": "Select Font File (.ttf / .otf / .ttc)",
            "filetypes": [("Font Files", "*.ttf *.otf *.ttc"), ("All Files", "*.*")],
        }
        if initial_dir:
            kwargs["initialdir"] = initial_dir
        fpath = self.filedialog.askopenfilename(**kwargs)
        if fpath:
            self.var_font_path.set(fpath)
            sfnt_family = str(read_sfnt_info(fpath).get("family_name") or "").strip()
            if sfnt_family:
                self.var_font.set(sfnt_family)
            elif not self.aegisub_mode or not self.var_font.get().strip():
                self.var_font.set(Path(fpath).stem)
            self.cfg["custom_font_path"] = fpath
            try:
                save_config({"custom_font_path": fpath})
            except Exception:
                pass
            self._schedule_render()

    def _on_dial_change(self, angle: float, altitude: float) -> None:
        self._syncing_light = True
        try:
            self.var_angle.set(round(angle, 1))
            self.var_altitude.set(round(altitude, 1))
            self._update_dial_readout()
        finally:
            self._syncing_light = False
        self._schedule_render()

    def _on_angle_entry(self) -> None:
        if self._syncing_light:
            return
        try:
            ang = float(self.var_angle.get()) % 360.0
            alt = max(0.0, min(90.0, float(self.var_altitude.get())))
        except Exception:
            return
        self.var_angle.set(round(ang, 1))
        self.var_altitude.set(round(alt, 1))
        self.light_dial.set_values(ang, alt)
        self._update_dial_readout()
        self._schedule_render()

    def _update_dial_readout(self) -> None:
        self.lbl_dial_readout.configure(
            text=f"Angle: {self.var_angle.get():.1f}°   Altitude: {self.var_altitude.get():.1f}°"
        )

    def _collect_params(self) -> BevelParams:
        return BevelParams(
            style=self.var_style.get(),
            technique=self.var_technique.get(),
            direction=self.var_direction.get(),
            size_px=int(round(float(self.var_size_px.get()))),
            depth_pct=int(round(float(self.var_depth_pct.get()))),
            soften=float(self.var_soften.get()),
            angle=float(self.var_angle.get()) % 360.0,
            altitude=max(0.0, min(90.0, float(self.var_altitude.get()))),
            contour=self.var_contour.get(),
            highlight_color=normalize_hex_color(self.var_hi_color.get(), "#FFFFFF"),
            highlight_opacity=int(round(float(self.var_hi_opacity.get()))),
            shadow_color=normalize_hex_color(self.var_sh_color.get(), "#000000"),
            shadow_opacity=int(round(float(self.var_sh_opacity.get()))),
            tonal_bands=int(round(float(self.var_bands.get()))),
            contour_precision=float(self.var_precision.get()),
            nudge_x=float(self.var_nudge_x.get()),
            nudge_y=float(self.var_nudge_y.get()),
            vectorize_base=bool(self.var_vectorize_base.get()),
        )

    def _collect_active_line(self) -> SubtitleLineSpec:
        raw_text = self.txt_input.get("1.0", "end-1c").replace("\r\n", "\n").replace("\n", "\\N")
        prx = int(self.var_prx.get()) if not self.aegisub_mode else self.active_line.play_res_x
        pry = int(self.var_pry.get()) if not self.aegisub_mode else self.active_line.play_res_y
        pos_x = (prx / 2.0) if not self.aegisub_mode else self.active_line.pos_x
        pos_y = (pry / 2.0) if not self.aegisub_mode else self.active_line.pos_y
        return dataclasses.replace(
            self.active_line,
            text=raw_text or " ",
            font_name=self.var_font.get().strip(),
            font_path=self.var_font_path.get().strip(),
            font_size=max(8.0, float(self.var_fs.get())),
            bold=bool(self.var_bold.get()),
            italic=bool(self.var_italic.get()),
            fill_color=normalize_hex_color(self.var_fill.get(), "#3A86FF"),
            pos_x=pos_x,
            pos_y=pos_y,
            play_res_x=prx,
            play_res_y=pry,
        )

    def _save_preferences(self) -> None:
        p = self._collect_params()
        updates: Dict[str, Any] = {
            "style": p.style,
            "technique": p.technique,
            "direction": p.direction,
            "size_px": p.size_px,
            "depth_pct": p.depth_pct,
            "soften": round(p.soften, 2),
            "angle": round(p.angle, 1),
            "altitude": round(p.altitude, 1),
            "contour": p.contour,
            "highlight_color": p.highlight_color,
            "highlight_opacity": p.highlight_opacity,
            "shadow_color": p.shadow_color,
            "shadow_opacity": p.shadow_opacity,
            "tonal_bands": p.tonal_bands,
            "contour_precision": round(p.contour_precision, 2),
            "nudge_x": round(p.nudge_x, 2),
            "nudge_y": round(p.nudge_y, 2),
            "vectorize_base": p.vectorize_base,
            "preview_bg": self.var_bg.get(),
            "preview_zoom": self.var_zoom.get(),
            "custom_font_path": self.var_font_path.get().strip() or str(self.cfg.get("custom_font_path") or ""),
        }
        if not self.aegisub_mode:
            line = self._collect_active_line()
            updates.update({
                "standalone_text": line.text,
                "standalone_font": line.font_name,
                "standalone_fs": line.font_size,
                "standalone_fill": line.fill_color,
                "standalone_play_res_x": line.play_res_x,
                "standalone_play_res_y": line.play_res_y,
                "standalone_bold": line.bold,
                "standalone_italic": line.italic,
            })
        try:
            save_config(updates)
        except Exception:
            pass

    def _schedule_render(self, immediate: bool = False) -> None:
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        if immediate:
            self._render_now()
        else:
            self._after_id = self.root.after(40, self._render_now)

    def _render_now(self) -> None:
        self._after_id = None
        try:
            line = self._collect_active_line()
            params = self._collect_params()
            gen = generate_ass_lines(line, params)
            self._last_result = gen
            img = render_preview_image(
                line,
                params,
                gen.glyph,
                gen.maps,
                bg_mode=self.var_bg.get(),
                video_frame=self._video_frame,
            )

            cw = max(120, self.preview_canvas.winfo_width())
            ch = max(120, self.preview_canvas.winfo_height())
            zoom_mode = self.var_zoom.get()
            iw, ih = img.size
            if zoom_mode == "100%":
                scale = 1.0 / SUPERSAMPLE
            elif zoom_mode == "200%":
                scale = 2.0 / SUPERSAMPLE
            else:  # Fit
                scale = min((cw - 24) / max(1, iw), (ch - 24) / max(1, ih), 1.5)

            dw = max(1, int(round(iw * scale)))
            dh = max(1, int(round(ih * scale)))
            resized = img.resize((dw, dh), Image.LANCZOS) if (dw != iw or dh != ih) else img

            self._photo_ref = self.ImageTk.PhotoImage(resized)
            self.preview_canvas.delete("all")
            self.preview_canvas.create_image(cw // 2, ch // 2, image=self._photo_ref, anchor=self.tk.CENTER)

            if self.var_bg.get() == "Video Frame" and self._video_frame is None:
                self.preview_canvas.create_text(
                    cw // 2,
                    22,
                    text="No video frame loaded — showing Dark Grid",
                    fill="#ffd166",
                    font=("TkDefaultFont", 8, "bold"),
                )

            raqm_badge = "Raqm OK" if gen.glyph.raqm_enabled else "No Raqm"
            self.lbl_stats.configure(
                text=f"Lines: {len(gen.lines)}  |  Vertices: {gen.vertex_count}  |  {raqm_badge}"
            )
            if line.font_name and not line.font_path:
                resolved_fam = str(read_sfnt_info(gen.glyph.font_path).get("family_name") or "").strip()
                if resolved_fam and resolved_fam.lower() != line.font_name.lower():
                    self.var_status.set(
                        f"Font '{line.font_name}' not found; using '{resolved_fam}' — use Browse Font... if needed"
                    )
                elif self.var_status.get().startswith("Font '"):
                    self.var_status.set("")
            elif self.var_status.get().startswith("Font '"):
                self.var_status.set("")
        except Exception as exc:
            self.lbl_stats.configure(text=f"Render error: {exc}")

    def _on_copy_clipboard(self) -> None:
        self._render_now()
        if not self._last_result:
            return
        line = self._collect_active_line()
        dialogue_lines = [format_dialogue_line(entry, line) for entry in self._last_result.lines]
        text_block = "\n".join(dialogue_lines)
        self.root.clipboard_clear()
        self.root.clipboard_append(text_block)
        self.root.update()
        self._save_preferences()
        self.var_status.set(f"Copied {len(dialogue_lines)} Dialogue: lines to clipboard!")

    def _on_apply_aegisub(self) -> None:
        if not self.payload:
            return
        self._save_preferences()
        params = self._collect_params()
        process_all = bool(self.var_batch_all.get()) if len(self.all_raw_lines) > 1 else False

        # Ensure edits made to active line text/font/color in the Studio are included
        active_updated = self._collect_active_line()
        payload_copy = dict(self.payload)
        lines_list = [dict(r) for r in self.all_raw_lines]
        if lines_list:
            lines_list[0].update({
                "text": active_updated.text,
                "font_name": active_updated.font_name,
                "font_path": active_updated.font_path,
                "font_size": active_updated.font_size,
                "bold": active_updated.bold,
                "italic": active_updated.italic,
                "fill_color": active_updated.fill_color,
            })
        payload_copy["lines"] = lines_list

        out_data = process_aegisub_payload(payload_copy, params, process_all=process_all)
        out_path = str(self.payload.get("output_path") or "")
        if out_path:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.applied = True
        self.root.destroy()

    def _on_reset_defaults(self) -> None:
        self.var_style.set(DEFAULT_SETTINGS["style"])
        self.var_technique.set(DEFAULT_SETTINGS["technique"])
        self.var_direction.set(DEFAULT_SETTINGS["direction"])
        self.var_size_px.set(DEFAULT_SETTINGS["size_px"])
        self.var_depth_pct.set(DEFAULT_SETTINGS["depth_pct"])
        self.var_soften.set(DEFAULT_SETTINGS["soften"])
        self.var_angle.set(DEFAULT_SETTINGS["angle"])
        self.var_altitude.set(DEFAULT_SETTINGS["altitude"])
        self.var_contour.set(DEFAULT_SETTINGS["contour"])
        self.var_hi_color.set(DEFAULT_SETTINGS["highlight_color"])
        self.btn_hi.configure(bg=DEFAULT_SETTINGS["highlight_color"], fg="#111111", text=DEFAULT_SETTINGS["highlight_color"])
        self.var_hi_opacity.set(DEFAULT_SETTINGS["highlight_opacity"])
        self.var_sh_color.set(DEFAULT_SETTINGS["shadow_color"])
        self.btn_sh.configure(bg=DEFAULT_SETTINGS["shadow_color"], fg="#ffffff", text=DEFAULT_SETTINGS["shadow_color"])
        self.var_sh_opacity.set(DEFAULT_SETTINGS["shadow_opacity"])
        self.var_bands.set(DEFAULT_SETTINGS["tonal_bands"])
        self.var_precision.set(DEFAULT_SETTINGS["contour_precision"])
        self.var_nudge_x.set(DEFAULT_SETTINGS["nudge_x"])
        self.var_nudge_y.set(DEFAULT_SETTINGS["nudge_y"])
        self.var_vectorize_base.set(DEFAULT_SETTINGS["vectorize_base"])
        self.light_dial.set_values(DEFAULT_SETTINGS["angle"], DEFAULT_SETTINGS["altitude"])
        self._update_dial_readout()
        self.var_status.set("Defaults restored.")
        self._schedule_render()

    def _on_close(self) -> None:
        self._save_preferences()
        if self.aegisub_mode and not self.applied and self.payload:
            out_path = str(self.payload.get("output_path") or "")
            if out_path and not os.path.exists(out_path):
                try:
                    Path(out_path).write_text(json.dumps({"applied": False}, indent=2), encoding="utf-8")
                except Exception:
                    pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Aegisub 3D Bevel & Emboss Studio")
    parser.add_argument("--aegisub", metavar="PAYLOAD_JSON", help="Launch Studio pre-populated from Aegisub payload JSON")
    parser.add_argument("--headless", metavar="PAYLOAD_JSON", help="Render Aegisub payload headlessly without GUI")
    parser.add_argument("--self-test", action="store_true", help="Verify Raqm shaping, Arabic/Latin bevel engine, and ASS output")
    parser.add_argument("--report", metavar="REPORT_JSON", help="Optional JSON report path for --self-test")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test(report_path=args.report)

    if args.headless:
        payload = json.loads(Path(args.headless).read_text(encoding="utf-8"))
        cfg = load_config()
        merged_settings = dict(DEFAULT_SETTINGS)
        merged_settings.update(cfg)
        if isinstance(payload.get("settings"), dict):
            merged_settings.update(payload["settings"])
        params = BevelParams.from_dict(merged_settings)
        process_all = bool(payload.get("process_all", True))
        out_data = process_aegisub_payload(payload, params, process_all=process_all)
        out_path = str(payload.get("output_path") or "")
        if out_path:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            print(json.dumps(out_data, ensure_ascii=False, indent=2))
        return 0

    payload_gui: Optional[Dict[str, Any]] = None
    if args.aegisub:
        payload_gui = json.loads(Path(args.aegisub).read_text(encoding="utf-8"))

    app = BevelStudioApp(payload=payload_gui)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
