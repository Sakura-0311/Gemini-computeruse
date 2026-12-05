from io import BytesIO
from unittest import TestCase

from PIL import Image, ImageChops, ImageDraw, UnidentifiedImageError

from gemini_computer_use.image_encoding import (
    DEFAULT_IMAGE_MAX_EDGE, DEFAULT_IMAGE_QUALITY, encode_capture, encode_capture_auto,
)
from ocr_smoke import fixture_frame


def png_fixture(size, mode="RGB", color="blue"):
    with Image.new(mode, size, color) as image, BytesIO() as file:
        image.save(file, "PNG")
        return file.getvalue()


class CaptureEncodingTests(TestCase):
    def test_png_passthrough_without_scaling(self):
        png = png_fixture((300, 400))
        encoded, size = encode_capture(png, "png", DEFAULT_IMAGE_QUALITY, None)
        self.assertIs(encoded, png)
        self.assertEqual(size, (300, 400))

    def test_transport_formats_preserve_aspect_ratio_and_size_limit(self):
        source = png_fixture((900, 1500))
        for image_format in ("png", "webp", "jpeg"):
            with self.subTest(image_format=image_format):
                data, size = encode_capture(source, image_format, DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE)
                self.assertEqual(size, (768, 1280))
                with Image.open(BytesIO(data)) as image:
                    self.assertEqual(image.size, size)
                    self.assertEqual(image.format, image_format.upper())
                    image.load()
        _, smaller_size = encode_capture(png_fixture((300, 400)), "webp", 80, 1280)
        self.assertEqual(smaller_size, (300, 400))

    def test_jpeg_flattens_transparent_pixels(self):
        png = png_fixture((32, 32), "RGBA", (230, 10, 20, 0))
        jpeg, _ = encode_capture(png, "jpeg", 80, None)
        with Image.open(BytesIO(jpeg)) as image:
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))

    def test_encoder_rejects_non_png_capture_data(self):
        jpeg, _ = encode_capture(png_fixture((8, 8)), "jpeg", 80, None)
        with self.assertRaises(UnidentifiedImageError):
            encode_capture(jpeg, "webp", 80, None)

    def test_auto_prefers_original_png_when_a_pattern_is_smaller(self):
        with Image.new("1", (512, 256)) as image, BytesIO() as encoded:
            draw = ImageDraw.Draw(image)
            for x in range(1, image.width, 2):
                draw.line((x, 0, x, image.height), fill=1)
            image.save(encoded, "PNG", optimize=True)
            png = encoded.getvalue()
        webp, _ = encode_capture(png, "webp", DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE)
        self.assertLess(len(png), len(webp))
        output, size, selected_format = encode_capture_auto(png, DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE)
        self.assertIs(output, png)
        self.assertEqual(size, (512, 256))
        self.assertEqual(selected_format, "png")

    def test_auto_keeps_the_webp_winner_for_an_ordinary_frame(self):
        png = png_fixture((900, 1500))
        webp, size = encode_capture(png, "webp", DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE)
        self.assertEqual(encode_capture_auto(png, DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE), (webp, size, "webp"))

    def test_auto_uses_a_size_limited_png_for_dense_text(self):
        png, _, _ = fixture_frame(dense=True)
        output, size, selected_format = encode_capture_auto(png, DEFAULT_IMAGE_QUALITY, DEFAULT_IMAGE_MAX_EDGE)
        self.assertEqual(selected_format, "png")
        self.assertEqual(size, (1280, 720))
        self.assertLess(len(output), len(png))
        with Image.open(BytesIO(png)) as source, Image.open(BytesIO(output)) as compressed:
            self.assertEqual(compressed.format, "PNG")
            with source.resize(size, Image.Resampling.NEAREST) as expected, compressed.convert("RGB") as actual:
                self.assertIsNone(ImageChops.difference(expected, actual).getbbox())
