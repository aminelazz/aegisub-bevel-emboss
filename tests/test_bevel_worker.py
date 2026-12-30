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


if __name__ == "__main__":
    unittest.main()
