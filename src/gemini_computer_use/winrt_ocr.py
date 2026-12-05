"""Windows OCR with capture-relative word bounds."""

import asyncio
from io import BytesIO
from itertools import islice
from threading import local

from PIL import Image


_local = local()


def _engine():
    if not hasattr(_local, "engine"):
        try:
            from winrt.windows.media.ocr import OcrEngine
        except ImportError:
            _local.engine = None
        else:
            languages = list(OcrEngine.available_recognizer_languages)
            supported = sorted(
                (language for language in languages if language.language_tag.casefold().startswith(("zh-hans", "en"))),
                key=lambda language: (language.language_tag.casefold() != "zh-hans-cn", language.language_tag),
            )
            _local.engine = None
            for language in supported:
                engine = OcrEngine.try_create_from_language(language)
                if engine is not None:
                    _local.engine = (engine, OcrEngine.max_image_dimension)
                    break
    return _local.engine


async def _recognize(engine, bitmap, cancelled):
    operation = engine.recognize_async(bitmap)
    result = asyncio.ensure_future(operation)
    try:
        async with asyncio.timeout(4):
            while not result.done():
                if cancelled and cancelled():
                    raise InterruptedError
                await asyncio.wait({result}, timeout=0.02)
        return result.result()
    finally:
        if not result.done():
            operation.cancel()
            result.cancel()


def recognize(image: bytes, *, local_region: bool, cancelled=None):
    selected = _engine()
    if selected is None:
        return None
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import Buffer

    engine, limit = selected
    if cancelled and cancelled():
        raise InterruptedError
    with Image.open(BytesIO(image)) as source:
        width, height = source.size
        scale = 2 if local_region and width < 1200 and height < 400 and max(source.size) * 2 <= limit else 1
        if max(source.size) > limit:
            raise ValueError("The capture exceeds the WinRT OCR size limit.")
        rgb = source.convert("RGBA")
        if scale == 2:
            with rgb:
                rgb = rgb.resize((width * scale, height * scale), Image.Resampling.BICUBIC)
        with rgb:
            pixels = rgb.tobytes("raw", "BGRA")
    buffer = Buffer(len(pixels))
    buffer.length = len(pixels)
    memoryview(buffer)[:] = pixels
    with SoftwareBitmap.create_copy_from_buffer(
        buffer, BitmapPixelFormat.BGRA8, width * scale, height * scale, BitmapAlphaMode.IGNORE,
    ) as bitmap:
        result = asyncio.run(_recognize(engine, bitmap, cancelled))
    words = []
    source_words = (word for line in result.lines for word in line.words)
    for word in islice(source_words, 151):
        bounds = word.bounding_rect
        words.append((word.text, None, [value / scale for value in (
            bounds.x, bounds.y, bounds.x + bounds.width, bounds.y + bounds.height,
        )]))
    return {"words": words[:150], "truncated": len(words) > 150,
            "language": engine.recognizer_language.language_tag, "scale": scale}
