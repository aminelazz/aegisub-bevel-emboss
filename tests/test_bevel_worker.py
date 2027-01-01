"""Automated unit & integration tests for bevel_worker.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bevel_worker as bw


class TestConfigAndHelpers(unittest.TestCase):
    def test_color_and_alpha_conversions(self) -> None:
        self.assertEqual(bw.hex_to_ass_bgr("#FF00AA"), "&HAA00FF&")
        self.assertEqual(bw.ass_bgr_to_hex("&HAA00FF&"), "#FF00AA")
        self.assertEqual(bw.ass_bgr_to_hex("&H80336699&"), "#996633")
        self.assertEqual(bw.opacity_pct_to_ass_alpha(100), "&H00&")
        self.assertEqual(bw.opacity_pct_to_ass_alpha(0), "&HFF&")
        self.assertEqual(bw.format_ass_time(0), "0:00:00.00")
        self.assertEqual(bw.format_ass_time(65430), "0:01:05.43")

    def test_config_merge_save_preserves_worker_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "aegisub" / "config" / "aegisub-bevel-emboss.json"
            bw.save_config({"worker_path": "/opt/bevel_worker.py", "size_px": 5}, path=cfg_file)
            self.assertTrue(cfg_file.is_file())
            bw.save_config({"size_px": 12, "style": "Emboss"}, path=cfg_file)
            loaded = bw.load_config(path=cfg_file)
            self.assertEqual(loaded["worker_path"], "/opt/bevel_worker.py")
            self.assertEqual(loaded["size_px"], 12)
            self.assertEqual(loaded["style"], "Emboss")

    def test_rtl_detection(self) -> None:
        self.assertTrue(bw.contains_rtl("أهلاً بكم"))
        self.assertTrue(bw.contains_rtl("بِسْمِ اللَّهِ"))
        self.assertFalse(bw.contains_rtl("BEVEL 3D"))


class TestBevelEngine(unittest.TestCase):
    def test_raqm_enabled(self) -> None:
        self.assertTrue(bw.raqm_available(), "Pillow Raqm support must be enabled for Arabic cursive shaping")

    def test_all_styles_techniques_directions_and_contours(self) -> None:
        arabic_spec = bw.SubtitleLineSpec(
            text="بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ",
            layer=3,
            font_size=72,
            bold=True,
            fill_color="#3A86FF",
            an=5,
            pos_x=960,
            pos_y=540,
        )
        for style in bw.STYLES:
            for tech in bw.TECHNIQUES:
                for direction in bw.DIRECTIONS:
                    params = bw.BevelParams(
                        style=style,
                        technique=tech,
                        direction=direction,
                        size_px=5,
                        tonal_bands=3,
                    )
                    res = bw.generate_ass_lines(arabic_spec, params)
                    self.assertTrue(res.glyph.raqm_enabled)
                    self.assertGreater(res.vertex_count, 20)
                    layers = [item["layer"] for item in res.lines]
                    self.assertIn(3, layers)
                    joined = "\n".join(item["text"] for item in res.lines)
                    self.assertIn("\\p2", joined)
                    if style == "Inner Bevel":
                        self.assertIn(4, layers)
                        self.assertIn(5, layers)
                        self.assertIn("\\clip(2,", joined)
                    elif style == "Outer Bevel":
                        self.assertIn("\\iclip(2,", joined)
                        self.assertNotIn(4, layers)
                    else:
                        self.assertIn("\\clip(2,", joined)
                        self.assertIn("\\iclip(2,", joined)

        u = np.linspace(0.0, 1.0, 64, dtype=np.float32)
        for contour in bw.CONTOURS:
            out = bw.apply_gloss_contour(u, contour)
            self.assertEqual(out.shape, u.shape)
            self.assertTrue(np.all(np.isfinite(out)))
            self.assertGreaterEqual(float(out.min()), -1e-5)
            self.assertLessEqual(float(out.max()), 1.0 + 1e-5)

    def test_vectorize_base_layer(self) -> None:
        spec = bw.SubtitleLineSpec(text="BEVEL 3D", layer=0, font_size=72, bold=True)
        params = bw.BevelParams(style="Inner Bevel", vectorize_base=True, tonal_bands=1)
        res = bw.generate_ass_lines(spec, params)
        self.assertEqual(len(res.lines), 3)  # Base vec + Shadow + Highlight
        self.assertEqual(res.lines[0]["effect"], "bevel-base-vec")
        self.assertIn("\\p2", res.lines[0]["text"])

    def test_move_omits_static_clip(self) -> None:
        spec = bw.SubtitleLineSpec(
            text="MOVING",
            layer=0,
            font_size=64,
            move=[200, 300, 800, 300, 0, 2000],
            fad=[200, 300],
        )
        res = bw.generate_ass_lines(spec, bw.BevelParams(style="Inner Bevel", tonal_bands=1))
        joined = "\n".join(item["text"] for item in res.lines)
        self.assertIn("\\move(200,300,800,300,0,2000)", joined)
        self.assertIn("\\fad(200,300)", joined)
        self.assertNotIn("\\clip(2,", joined)
        self.assertNotIn("\\iclip(2,", joined)

    def test_frz_and_multiline(self) -> None:
        spec = bw.SubtitleLineSpec(
            text="Line 1\\Nالسطر الثاني",
            layer=0,
            font_size=64,
            frz=15.0,
            an=5,
            pos_x=960,
            pos_y=540,
        )
        res = bw.generate_ass_lines(spec, bw.BevelParams(style="Emboss", tonal_bands=2))
        joined = "\n".join(item["text"] for item in res.lines)
        self.assertIn("\\frz15", joined)
        self.assertIn("Line 1\\Nالسطر الثاني", joined)

    def test_preview_backgrounds_and_video_extraction(self) -> None:
        spec = bw.SubtitleLineSpec(text="BEVEL 3D", font_size=72, pos_x=160, pos_y=90)
        params = bw.BevelParams(style="Pillow Emboss", size_px=5)
        gen = bw.generate_ass_lines(spec, params)

        for bg in ("Dark Grid", "Checkerboard"):
            img = bw.render_preview_image(spec, params, gen.glyph, gen.maps, bg_mode=bg)
            self.assertEqual(img.mode, "RGB")
            self.assertGreater(img.width, 50)
            self.assertGreater(img.height, 50)

        # Create synthetic video file using OpenCV and verify frame decoding
        with tempfile.TemporaryDirectory() as tmp:
            vid_path = Path(tmp) / "test.mp4"
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            writer = cv2.VideoWriter(str(vid_path), fourcc, 10.0, (320, 180))
            self.assertTrue(writer.isOpened())
            frame = np.full((180, 320, 3), (40, 90, 180), dtype=np.uint8)
            writer.write(frame)
            writer.release()

            decoded = bw.extract_video_frame(str(vid_path), frame_index=0)
            self.assertIsNotNone(decoded)
            assert decoded is not None
            self.assertEqual(decoded.size, (320, 180))
            img_vid = bw.render_preview_image(
                spec, params, gen.glyph, gen.maps, bg_mode="Video Frame", video_frame=decoded
            )
            self.assertEqual(img_vid.mode, "RGB")

    def test_headless_cli_and_self_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload_path = Path(tmp) / "payload.json"
            output_path = Path(tmp) / "output.json"
            report_path = Path(tmp) / "report.json"

            payload = {
                "play_res_x": 1920,
                "play_res_y": 1080,
                "output_path": str(output_path),
                "settings": {"style": "Inner Bevel", "tonal_bands": 2},
                "lines": [
                    {
                        "line_index": 10,
                        "layer": 0,
                        "text": "أهلاً بكم",
                        "font_size": 72,
                        "fill_color": "#FFD166",
                        "pos_x": 960,
                        "pos_y": 540,
                        "an": 5,
                    },
                    {
                        "line_index": 11,
                        "layer": 1,
                        "text": "TITLE",
                        "font_size": 80,
                        "fill_color": "#FF595E",
                        "pos_x": 960,
                        "pos_y": 300,
                        "an": 5,
                    },
                ],
            }
            payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bevel_worker.py"), "--headless", str(payload_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertTrue(out["applied"])
            self.assertEqual(len(out["results"]), 2)
            self.assertEqual(out["results"][0]["line_index"], 10)
            self.assertEqual(out["results"][1]["line_index"], 11)

            proc2 = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bevel_worker.py"), "--self-test", "--report", str(report_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["raqm"])


class TestWindowsNexusFontResolver(unittest.TestCase):
    def test_parse_win_font_name_and_style(self) -> None:
        self.assertEqual(bw._parse_win_font_name_and_style("Cairo Bold (TrueType)"), ("Cairo", "Bold"))
        self.assertEqual(bw._parse_win_font_name_and_style("Segoe UI Bold Italic (TrueType)"), ("Segoe UI", "Bold Italic"))
        self.assertEqual(bw._parse_win_font_name_and_style("Amiri Italic (OpenType)"), ("Amiri", "Italic"))
        self.assertEqual(bw._parse_win_font_name_and_style("MS Gothic & MS UI Gothic (TrueType)"), ("MS Gothic", "Regular"))

    def test_mocked_hklm_hkcu_nexusfont_and_gdi_enrichment(self) -> None:
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            # Create dummy external font files simulating NexusFont-loaded paths
            ext_reg = Path(tmp) / "AR_042.ttf"
            ext_bold = Path(tmp) / "AR_043.otf"
            ext_reg.write_bytes(b"")
            ext_bold.write_bytes(b"")

            fake_data = {
                "HKLM": [
                    ("Cairo Regular (TrueType)", str(ext_reg)),
                ],
                "HKCU": [
                    ("ExternalAlias (OpenType)", str(ext_bold)),
                ],
            }

            class _FakeKey:
                def __init__(self, hive: str) -> None:
                    self.hive = hive
                def __enter__(self) -> "_FakeKey":
                    return self
                def __exit__(self, *args: object) -> None:
                    return None

            fake_winreg = types.SimpleNamespace(
                HKEY_LOCAL_MACHINE="HKLM",
                HKEY_CURRENT_USER="HKCU",
                OpenKey=lambda hive, subkey: _FakeKey(hive),
                EnumValue=lambda key, idx: (
                    (fake_data[key.hive][idx][0], fake_data[key.hive][idx][1], 1)
                    if idx < len(fake_data[key.hive])
                    else (_ for _ in ()).throw(OSError("no more values"))
                ),
            )

            with (
                mock.patch.dict(sys.modules, {"winreg": fake_winreg}),
                mock.patch.object(bw, "_gdi_font_resource_description", side_effect=lambda p: "Cairo" if p == str(ext_reg) else "Cairo Bold"),
                mock.patch.object(bw, "_gdi_font_resource_logfont_style", side_effect=lambda p: (False, False) if p == str(ext_reg) else (True, False)),
            ):
                found = bw._collect_windows_registry_fonts()
                self.assertIn(("Cairo", "Regular", str(ext_reg)), found)
                self.assertIn(("Cairo", "Bold", str(ext_bold)), found)

    def test_custom_font_path_default_and_persistence(self) -> None:
        self.assertIn("custom_font_path", bw.DEFAULT_SETTINGS)
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "aegisub-bevel-emboss.json"
            bw.save_config({"custom_font_path": "/fonts/MyCustomArabic.ttf"}, path=cfg_file)
            loaded = bw.load_config(path=cfg_file)
            self.assertEqual(loaded["custom_font_path"], "/fonts/MyCustomArabic.ttf")

    def test_windows_gdi_nexusfont_extraction_mocked(self) -> None:
        import ctypes
        from unittest import mock

        dejavu = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        self.assertTrue(os.path.isfile(dejavu))
        font_bytes = Path(dejavu).read_bytes()

        class _FakeGDI32:
            def __init__(self, actual_face: str) -> None:
                self.actual_face = actual_face
                self.cleaned = {"dc": False, "obj": False}

            def CreateCompatibleDC(self, _hdc: object) -> int:
                return 1001

            def CreateFontIndirectW(self, _lf_ptr: object) -> int:
                return 2002

            def SelectObject(self, _hdc: object, _obj: object) -> int:
                return 3003

            def GetTextFaceW(self, _hdc: object, _n: int, buf: object) -> int:
                buf.value = self.actual_face  # type: ignore[attr-defined]
                return len(self.actual_face)

            def GetFontData(self, _hdc: object, dw_table: int, _off: int, buf: object, cb: int) -> int:
                if dw_table != 0:
                    return 0xFFFFFFFF
                if buf is None:
                    return len(font_bytes)
                n = min(cb, len(font_bytes))
                ctypes.memmove(buf, font_bytes, n)
                return n

            def DeleteObject(self, _obj: object) -> int:
                self.cleaned["obj"] = True
                return 1

            def DeleteDC(self, _hdc: object) -> int:
                self.cleaned["dc"] = True
                return 1

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "gdi_cache"
            fake_gdi_ok = _FakeGDI32("NexusArabicTest")
            bw._extract_windows_gdi_font.cache_clear()
            with (
                mock.patch.object(bw, "os") as mock_os,
                mock.patch.object(bw, "_get_win32_gdi32", return_value=fake_gdi_ok),
                mock.patch.object(bw, "_GDI_CACHE_DIR", cache_dir),
                mock.patch.object(bw, "_get_font_lookup_map", return_value={}),
                mock.patch.object(bw, "list_system_fonts", return_value=[]),
            ):
                mock_os.name = "nt"
                mock_os.path = os.path
                mock_os.fdopen = os.fdopen
                mock_os.replace = os.replace
                mock_os.unlink = os.unlink
                resolved = bw.resolve_font_file("NexusArabicTest", prefer_arabic=True)
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertTrue(os.path.isfile(resolved))
                self.assertTrue(resolved.endswith(".ttf"))
                self.assertTrue(fake_gdi_ok.cleaned["dc"] and fake_gdi_ok.cleaned["obj"])

            # Verify GDI substitution mismatch (e.g. asked for MissingFont, got Arial) is rejected
            fake_gdi_sub = _FakeGDI32("Arial")
            bw._extract_windows_gdi_font.cache_clear()
            with (
                mock.patch.object(bw, "os") as mock_os,
                mock.patch.object(bw, "_get_win32_gdi32", return_value=fake_gdi_sub),
                mock.patch.object(bw, "_GDI_CACHE_DIR", cache_dir),
            ):
                mock_os.name = "nt"
                self.assertIsNone(bw._extract_windows_gdi_font("MissingFont", False, False))
            bw._extract_windows_gdi_font.cache_clear()


class TestFontMetricsItalicAndLibass(unittest.TestCase):
    def test_os2_win_metrics_calibration(self) -> None:
        from unittest import mock

        freeserif = "/usr/share/fonts/truetype/freefont/FreeSerif.ttf"
        if os.path.isfile(freeserif):
            info = bw.read_sfnt_info(freeserif)
            self.assertEqual(info["upm"], 1000)
            self.assertGreater(info["win_asc"] + info["win_desc"], 1100)
            self.assertTrue(info["has_arabic"])
            em_px, win_asc_px, win_desc_px, _ = bw.get_ass_font_metrics(freeserif, 130.0, supersample=2)
            self.assertAlmostEqual(win_asc_px + win_desc_px, 260.0, delta=2.0)
            self.assertEqual(em_px, bw.calibrate_ass_font_size(freeserif, 130.0, supersample=2))

        # Extreme Arabic font where usWinAscent+usWinDescent = 4400 vs UPM = 1000
        # Old hhea/sTypo calibration blew up fs=130 to ~570; OS/2 calibration scales down to ~59 px em!
        fake_info = {
            "upm": 1000,
            "win_asc": 3100,
            "win_desc": 1300,
            "hhea_asc": 800,
            "hhea_desc": -200,
            "typo_asc": 800,
            "typo_desc": -200,
            "is_italic": False,
            "is_bold": False,
            "family_name": "TallArabic",
            "has_arabic": True,
        }
        with mock.patch.object(bw, "read_sfnt_info", return_value=fake_info):
            em_px, w_asc, w_desc, _ = bw.get_ass_font_metrics("dummy.ttf", 130.0, supersample=2)
            self.assertEqual(em_px, 59)
            self.assertAlmostEqual(w_asc + w_desc, 260.0, delta=2.0)

    def test_faux_italic_shears_upright_font_and_skips_native_italic(self) -> None:
        unifont = "/usr/share/fonts/opentype/unifont/unifont.otf"
        if os.path.isfile(unifont):
            up_info = bw.read_sfnt_info(unifont)
            self.assertFalse(up_info["is_italic"])
            params = bw.BevelParams(style="Inner Bevel", size_px=3)
            g_up = bw.render_glyph_mask(
                bw.SubtitleLineSpec(text="I", font_path=unifont, font_size=130, italic=False),
                params,
            )
            g_it = bw.render_glyph_mask(
                bw.SubtitleLineSpec(text="I", font_path=unifont, font_size=130, italic=True),
                params,
            )
            ys0, xs0 = np.nonzero(g_up.binary_mask > 0)
            ys1, xs1 = np.nonzero(g_it.binary_mask > 0)
            dx0 = float(xs0[ys0 == ys0.min()].mean() - xs0[ys0 == ys0.max()].mean())
            dx1 = float(xs1[ys1 == ys1.min()].mean() - xs1[ys1 == ys1.max()].mean())
            self.assertAlmostEqual(dx0, 0.0, delta=1.5)
            self.assertGreater(dx1, 10.0)  # Top leans right (+x) for faux italic!

        freeserif_it = "/usr/share/fonts/truetype/freefont/FreeSerifItalic.ttf"
        if os.path.isfile(freeserif_it):
            self.assertTrue(bw.read_sfnt_info(freeserif_it)["is_italic"])

    def test_vector_lines_reset_fscx_fscy(self) -> None:
        spec = bw.SubtitleLineSpec(
            text="BEVEL",
            layer=0,
            font_size=72,
            fscx=150.0,
            fscy=120.0,
            frz=0.0,
        )
        res = bw.generate_ass_lines(spec, bw.BevelParams(style="Emboss", vectorize_base=True, tonal_bands=1))
        for item in res.lines:
            if "\\p2" in item["text"]:
                self.assertIn("\\fscx100\\fscy100", item["text"])
                self.assertIn("\\frz0", item["text"])

    def test_libass_alignment_and_faux_italic(self) -> None:
        import ctypes

        try:
            libass = ctypes.CDLL("libass.so.9")
        except OSError:
            self.skipTest("libass.so.9 not available")

        class _ASSImage(ctypes.Structure):
            pass

        _ASSImage._fields_ = [
            ("w", ctypes.c_int), ("h", ctypes.c_int), ("stride", ctypes.c_int),
            ("bitmap", ctypes.POINTER(ctypes.c_uint8)), ("color", ctypes.c_uint32),
            ("dst_x", ctypes.c_int), ("dst_y", ctypes.c_int),
            ("next", ctypes.POINTER(_ASSImage)), ("type", ctypes.c_int),
        ]
        libass.ass_library_init.restype = ctypes.c_void_p
        libass.ass_renderer_init.argtypes = [ctypes.c_void_p]
        libass.ass_renderer_init.restype = ctypes.c_void_p
        libass.ass_set_frame_size.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        libass.ass_set_fonts.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        libass.ass_read_memory.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
        libass.ass_read_memory.restype = ctypes.c_void_p
        libass.ass_render_frame.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_longlong, ctypes.POINTER(ctypes.c_int)]
        libass.ass_render_frame.restype = ctypes.POINTER(_ASSImage)

        def _render_bbox(ass_doc: str) -> tuple[int, int, int, int]:
            lib = libass.ass_library_init()
            ren = libass.ass_renderer_init(lib)
            libass.ass_set_frame_size(ren, 1920, 1080)
            libass.ass_set_fonts(ren, None, b"sans-serif", 1, None, 1)
            raw = ass_doc.encode("utf-8")
            track = libass.ass_read_memory(lib, raw, len(raw), None)
            changed = ctypes.c_int(0)
            img_p = libass.ass_render_frame(ren, track, 1000, ctypes.byref(changed))
            canvas = np.zeros((1080, 1920), dtype=np.uint8)
            while img_p:
                im = img_p.contents
                if im.w > 0 and im.h > 0:
                    buf = np.ctypeslib.as_array(im.bitmap, shape=(im.h, im.stride))[:, : im.w]
                    y0 = max(0, im.dst_y)
                    x0 = max(0, im.dst_x)
                    y1 = min(1080, im.dst_y + im.h)
                    x1 = min(1920, im.dst_x + im.w)
                    if y1 > y0 and x1 > x0:
                        sub = buf[y0 - im.dst_y : y1 - im.dst_y, x0 - im.dst_x : x1 - im.dst_x]
                        canvas[y0:y1, x0:x1] = np.maximum(canvas[y0:y1, x0:x1], sub)
                img_p = im.next
            ys, xs = np.nonzero(canvas > 64)
            self.assertGreater(xs.size, 0)
            return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)

        header = (
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,DejaVu Sans,130,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,10,10,10,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        for font_name, text, italic in (
            ("FreeSerif", "أهلاً بكم", False),
            ("Unifont", "HELLO", True),
        ):
            spec = bw.SubtitleLineSpec(
                text=text, font_name=font_name, font_size=130, italic=italic, an=5, pos_x=960, pos_y=540
            )
            gen = bw.generate_ass_lines(spec, bw.BevelParams(style="Inner Bevel", vectorize_base=True, tonal_bands=1))
            # Compare libass native text against our vectorized base drawing
            native_spec = bw.generate_ass_lines(spec, bw.BevelParams(style="Inner Bevel", vectorize_base=False, tonal_bands=1))
            bb_text = _render_bbox(header + bw.format_dialogue_line(native_spec.lines[0], spec) + "\n")
            bb_vec = _render_bbox(header + bw.format_dialogue_line(gen.lines[0], spec) + "\n")
            self.assertLessEqual(abs(bb_vec[0] - bb_text[0]), 6, f"{font_name}: left {bb_vec} vs {bb_text}")
            self.assertLessEqual(abs(bb_vec[2] - bb_text[2]), 6, f"{font_name}: right {bb_vec} vs {bb_text}")
            self.assertLessEqual(abs(bb_vec[1] - bb_text[1]), 4, f"{font_name}: top {bb_vec} vs {bb_text}")
            self.assertLessEqual(abs(bb_vec[3] - bb_text[3]), 4, f"{font_name}: bottom {bb_vec} vs {bb_text}")


if __name__ == "__main__":
    unittest.main()
