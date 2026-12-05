from io import BytesIO
import unittest

from PIL import Image

from gemini_computer_use.screen_marks import annotate_capture, ocr_marks, uia_marks


class ScreenMarksTests(unittest.TestCase):
    def test_physical_boxes_and_points_with_negative_origin_and_dpi_scaling(self):
        visible = {"control_type": "Button", "name": "Open", "runtime_id": [1],
                   "rect": [-110, 30, -30, 84], "enabled": True}
        metadata = {"width": 80, "height": 40, "rect": [-100, 20, 60, 100],
                    "pixel_to_screen_scale": [2.0, 2.0], "input_ready": True,
                    "accessibility": {"elements": [
                        visible,
                        {**visible, "runtime_id": [2], "password": True},
                        {**visible, "runtime_id": [3], "offscreen": True},
                        {**visible, "runtime_id": [4], "enabled": False},
                    ]}}
        marks = uia_marks(metadata)
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["rect"], (0, 5, 35, 32))
        original = BytesIO()
        with Image.new("RGB", (80, 40), "white") as image:
            image.save(original, "PNG")
        annotated, result = annotate_capture(original.getvalue(), metadata, marks, "uia")
        self.assertNotEqual(annotated, original.getvalue())
        self.assertEqual(result["items"][0]["screen_point"], [-65, 57])
        self.assertEqual(result["items"][0]["runtime_id"], [1])

    def test_background_ocr_boxes_are_read_only_and_already_in_capture_space(self):
        metadata = {"width": 80, "height": 40, "input_ready": False}
        marks = ocr_marks(metadata, {
            "coordinate_space": "image_pixels",
            "words": [{"text": "Visible", "rect": [10, 10, 90, 30]}],
        })
        self.assertEqual(marks, [{"rect": (10, 10, 80, 30), "label": "Visible"}])
        original = BytesIO()
        with Image.new("RGB", (80, 40)) as image:
            image.save(original, "PNG")
        _, result = annotate_capture(original.getvalue(), metadata, marks, "ocr")
        self.assertNotIn("screen_point", result["items"][0])
