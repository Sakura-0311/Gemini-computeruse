"""Benchmark, security, coordinate mapping, and integration tests for pure .NET NCC template matching."""

from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import MethodType
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from desktop_smoke import Client
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.template_match import (
    TemplateMatcherWorker,
    map_match_coordinates,
    validate_scales,
    validate_template_path,
)
from gemini_computer_use.windows import WindowsObserver
from test_full_access_phase_one import instance


def _make_ui_scene(width: int = 1920, height: int = 1080, *, target_pos: tuple[int, int] | None = (1234, 678), icon_size: int = 32) -> tuple[bytes, bytes]:
    img = Image.new("RGB", (width, height), (242, 245, 249))
    draw = ImageDraw.Draw(img)
    # Draw realistic UI header/cards so the scene is non-trivial
    draw.rectangle([0, 0, width - 1, 64], fill=(32, 42, 58))
    for col in range(40, width - 160, 220):
        draw.rectangle([col, 100, col + 180, 220], fill=(255, 255, 255), outline=(210, 218, 226))
        draw.rectangle([col + 16, 120, col + 76, 140], fill=(120, 135, 155))

    # Build a distinctive 32x32 icon template
    tpl = Image.new("RGB", (icon_size, icon_size), (24, 96, 210))
    tdraw = ImageDraw.Draw(tpl)
    tdraw.ellipse([4, 4, icon_size - 5, icon_size - 5], fill=(255, 214, 52), outline=(255, 255, 255))
    tdraw.line([4, 4, icon_size - 5, icon_size - 5], fill=(20, 40, 80), width=2)

    if target_pos is not None:
        img.paste(tpl, target_pos)

    img_buf = BytesIO()
    img.save(img_buf, format="PNG")
    tpl_buf = BytesIO()
    tpl.save(tpl_buf, format="PNG")
    return img_buf.getvalue(), tpl_buf.getvalue()


class TemplateMatchTests(unittest.TestCase):
    def setUp(self):
        self.worker = TemplateMatcherWorker()
        self.addCleanup(self.worker.close)

    def test_1920x1080_single_scale_accuracy_and_speed(self):
        img_bytes, tpl_bytes = _make_ui_scene(1920, 1080, target_pos=(1234, 678), icon_size=32)
        # Warm up persistent worker once (CLR startup), then benchmark single-scale matching
        warm = self.worker.match(img_bytes, tpl_bytes, threshold=0.85, scales=[1.0])
        self.assertTrue(warm["matched"])

        res = self.worker.match(img_bytes, tpl_bytes, threshold=0.85, scales=[1.0])
        self.assertTrue(res["matched"])
        self.assertGreaterEqual(res["score"], 0.99)
        self.assertEqual(res["bbox"], [1234, 678, 1266, 710])
        self.assertEqual(res["center_capture"], [1250, 694])
        self.assertLessEqual(res["elapsed_ms"], 150.0)

        mapped = map_match_coordinates(res, {"rect": [100, 200, 2020, 1280], "width": 1920, "height": 1080})
        self.assertEqual(mapped["bbox"], [1334, 878, 1366, 910])
        self.assertEqual(mapped["pixel"], [1350, 894])
        nx, ny = mapped["normalized_1000"]
        rx, ry = Desktop._normalized_point([100, 200, 2020, 1280], nx, ny)
        self.assertLessEqual(abs(rx - 1350), 1)
        self.assertLessEqual(abs(ry - 894), 1)

    def test_missing_target_returns_matched_false(self):
        img_bytes, tpl_bytes = _make_ui_scene(1920, 1080, target_pos=None, icon_size=32)
        res = self.worker.match(img_bytes, tpl_bytes, threshold=0.80, scales=[1.0])
        self.assertFalse(res["matched"])
        self.assertIsNone(res.get("bbox"))
        mapped = map_match_coordinates(res, {"rect": [0, 0, 1920, 1080], "width": 1920, "height": 1080})
        self.assertFalse(mapped["matched"])
        self.assertIsNone(mapped["bbox"])
        self.assertIsNone(mapped["pixel"])
        self.assertIsNone(mapped["normalized_1000"])

    def test_multiscale_dpi_matching_and_scale_validation(self):
        img_bytes, _ = _make_ui_scene(1280, 720, target_pos=(400, 300), icon_size=40)
        # Create a 32x32 template (target is 1.25x larger -> scale 1.25 should match!)
        _, tpl_32 = _make_ui_scene(64, 64, target_pos=None, icon_size=32)
        res = self.worker.match(img_bytes, tpl_32, threshold=0.80, scales=[0.9, 1.0, 1.25])
        self.assertTrue(res["matched"])
        self.assertAlmostEqual(res["scale"], 1.25, places=2)
        cx, cy = res["center_capture"]
        self.assertLessEqual(abs(cx - 420), 2)
        self.assertLessEqual(abs(cy - 320), 2)

        for bad_scales in ([], [0.1], [2.5], [1.0, 1.1, 1.2, 1.3, 1.4, 1.5]):
            with self.assertRaises(ActionRejected):
                validate_scales(bad_scales)

    def test_template_path_security_validation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_png = root / "icon.png"
            _, tpl_bytes = _make_ui_scene(64, 64, target_pos=None, icon_size=32)
            valid_png.write_bytes(tpl_bytes)
            self.assertEqual(validate_template_path(str(valid_png)), tpl_bytes)

            bad_txt = root / "icon.txt"
            bad_txt.write_text("not an image", encoding="utf-8")

            real_dir = root / "real"
            real_dir.mkdir()
            (real_dir / "nested.png").write_bytes(tpl_bytes)
            junction = root / "junc"
            subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(junction), str(real_dir)],
                check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                for bad in (
                    "relative.png",
                    str(root) + r"\..\escape.png",
                    r"\\server\share\icon.png",
                    r"\\.\C:\icon.png",
                    str(bad_txt),
                    str(junction / "nested.png"),
                ):
                    with self.subTest(path=bad), self.assertRaises(ActionRejected):
                        validate_template_path(bad)
            finally:
                junction.rmdir()

            # Protected directory rejection
            with self.assertRaises(ActionRejected):
                validate_template_path(str(valid_png), protected_dirs=(root,))

    def test_observe_window_requires_authorized_lease_and_returns_coordinates(self):
        with TemporaryDirectory() as tmp:
            tpl_file = Path(tmp) / "btn.png"
            img_bytes, tpl_bytes = _make_ui_scene(800, 600, target_pos=(250, 180), icon_size=32)
            tpl_file.write_bytes(tpl_bytes)

            with instance(full=True) as runtime:
                client = Client(runtime.port, runtime.credential)
                try:
                    # Unauthorized lease must fail closed
                    client.tool(
                        "observe_window",
                        denied=True,
                        lease="invalid-lease",
                        template_path=str(tpl_file),
                    )

                    runtime.observer.editor["rect"] = [100, 50, 900, 650]
                    runtime.observer.active = runtime.observer.editor
                    runtime.observer._template_worker = self.worker
                    runtime.observer.match_template = MethodType(WindowsObserver.match_template, runtime.observer)

                    with patch.object(
                        runtime.observer,
                        "screenshot",
                        return_value=(img_bytes, {
                            "hwnd": runtime.observer.editor["hwnd"],
                            "rect": [100, 50, 900, 650],
                            "width": 800, "height": 600, "dpi": 96, "scope": "window_client",
                        }),
                    ):
                        task = client.tool("begin_desktop_session")["desktop_session"]
                        lease = client.tool("select_foreground", desktop_session=task)["lease"]
                        raw = client.result("tools/call", {
                            "name": "observe_window",
                            "arguments": {
                                "lease": lease,
                                "include_screenshot": True,
                                "include_text": False,
                                "template_path": str(tpl_file),
                                "template_threshold": 0.85,
                            },
                        })
                        meta = json.loads(raw["content"][0]["text"])
                        self.assertIn("observation", meta)
                        tm = meta["template_match"]
                        self.assertTrue(tm["matched"])
                        self.assertEqual(tm["bbox"], [350, 230, 382, 262])
                        self.assertEqual(tm["pixel"], [366, 246])
                        self.assertEqual(len(tm["normalized_1000"]), 2)
                finally:
                    client.request("DELETE")


if __name__ == "__main__":
    unittest.main()
