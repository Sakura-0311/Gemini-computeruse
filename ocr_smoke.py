"""Exercise the isolated OCR worker on synthetic sparse and dense frames."""

import argparse
from difflib import SequenceMatcher
from io import BytesIO
import json
from math import ceil
from pathlib import Path
from statistics import median
import subprocess
import sys
import time
from unittest.mock import patch

import numpy
from PIL import Image, ImageDraw, ImageFont
from rapidocr.ch_ppocr_det import TextDetOutput

from gemini_computer_use.ocr_worker import OcrWorker, OcrWorkerError, _BoundedDetector


WORKER_PATH = Path(__file__).resolve().parent / "src" / "gemini_computer_use" / "ocr_worker.py"
NATIVE_TEXT = (
    "设置  显示比例  系统状态",
    "Windows settings  Line 01 / lI1",
    "文件另存为  项目编号 2026",
)


def verify_detection_order():
    # Deliberately scramble geometry, including two columns on the first row.
    positions = [(80, 5), (10, 8), *((10, 20 + row * 12) for row in range(26))]
    source = [(positions[index], float(index)) for index in reversed(range(len(positions)))]
    boxes = numpy.array([
        [(x, y), (x + 6, y), (x + 6, y + 5), (x, y + 5)] for (x, y), _ in source
    ])
    scores = [score for _, score in source]

    class Detector:
        def sorted_boxes(self, candidates):
            return candidates[::-1]

        def __call__(self, _image):
            return TextDetOutput(boxes=self.sorted_boxes(boxes), scores=scores.copy())

    detector = _BoundedDetector(Detector())
    result = detector(None)
    expected = [(positions[1], 1.0), (positions[0], 0.0)]
    expected.extend((positions[index], float(index)) for index in range(2, 24))
    actual = [(tuple(box[0]), score) for box, score in zip(result.boxes, result.scores, strict=True)]
    assert actual == expected and detector.detected_lines == len(positions)


def fixture_frame(dense):
    width, height = (1536, 864) if dense else (900, 680)
    frame = Image.new("RGB", (width, height), "#f5f6f8")
    draw = ImageDraw.Draw(frame)
    font = ImageFont.truetype("segoeui.ttf", 17 if dense else 36)
    for row in range(43 if dense else 4):
        line = f"{row:02d} OCR WORKER SYNTHETIC FRAME      Test measurements only. " * (3 if dense else 1)
        draw.text((14, 12 + (19 if dense else 100) * row), line, fill="#23262d", font=font)
    png = BytesIO()
    frame.save(png, "PNG", compress_level=3)
    return png.getvalue(), width, height


def native_frames(text=NATIVE_TEXT, *, font_points=9, columns=False):
    from p1_performance_smoke import fixture_window
    from gemini_computer_use.windows import WindowsObserver, _client_bounds

    observer = WindowsObserver()
    if not observer.is_interactive():
        raise RuntimeError("Native OCR fixtures require the interactive Windows desktop.")
    try:
        for dpi in (96, 120, 144):
            with fixture_window(native_text=text, render_dpi=dpi, font_points=font_points,
                                native_columns=columns) as (hwnd, call, _):
                png, meta = call(observer.screenshot_background, hwnd)
                assert meta["backend"] == "windows_graphics_capture"
                with Image.open(BytesIO(png)) as image:
                    left, top, _, _ = _client_bounds(hwnd)
                    rect = meta["rect"]
                    assert meta["pixel_to_screen_scale"] == [1, 1]
                    x, y = left - rect[0], top - rect[1]
                    right, bottom = (395, 72) if columns else (445, 110)
                    with image.crop((x + 4, y + 4, x + right, y + bottom)) as region:
                        cropped = BytesIO()
                        region.save(cropped, "PNG")
                yield dpi, observer.window_info(hwnd)["dpi"], png, cropped.getvalue()
    finally:
        observer.capture_worker.close()
        observer.close_ocr()


def upscaled(png):
    with Image.open(BytesIO(png)) as image:
        # Do not exceed the detector's existing long-edge budget.
        if max(image.size) * 2 > 1080:
            return png
        with image.resize((image.width * 2, image.height * 2), Image.Resampling.BICUBIC) as doubled:
            output = BytesIO()
            doubled.save(output, "PNG", compress_level=1)
            return output.getvalue()


def hit_rate(outcome, expected):
    def normalize(value):
        return "".join(value.split())
    target = normalize(expected)
    actual = normalize("".join(word[0] for word in outcome["words"]))
    return sum(block.size for block in SequenceMatcher(None, target, actual, autojunk=False).get_matching_blocks()) / len(target)


def compare_winrt_native(samples):
    from gemini_computer_use.winrt_ocr import recognize

    expected = "".join(NATIVE_TEXT)
    for requested_dpi, monitor_dpi, _, crop in native_frames():
        with Image.open(BytesIO(crop)) as image:
            width, height = image.size
        series = {}
        for zoom in (False, True):
            first = recognize(crop, local_region=zoom)
            assert first is not None, "A supported WinRT OCR language is required."
            assert all(0 <= left <= right <= width and 0 <= top <= bottom <= height
                       for _, _, (left, top, right, bottom) in first["words"])
            elapsed = []
            for _ in range(samples):
                started = time.perf_counter()
                result = recognize(crop, local_region=zoom)
                elapsed.append((time.perf_counter() - started) * 1000)
            series[f"{first['scale']}x"] = {
                "hit_rate": round(hit_rate(result, expected), 3), "p50_ms": round(median(elapsed), 2),
                "p95_ms": round(sorted(elapsed)[ceil(len(elapsed) * .95) - 1], 2),
            }
        print(json.dumps({"fixture_render_dpi": requested_dpi, "monitor_dpi": monitor_dpi,
                          "samples": samples, **series}), flush=True)


def compare_native_regions(samples=20):
    """Use six native captures and reuse each crop for paired 1x/2x trials."""
    layout = ("列号 Column A", "状态 Ready", "金额 Total 012", "日期 Date 03")
    cohorts = ((NATIVE_TEXT, 9, False), (layout, 8, True))
    rates = []
    for lines, points, columns in cohorts:
        for dpi, monitor_dpi, _, region in native_frames(lines, font_points=points, columns=columns):
            durations = [[], []]
            scores = [[], []]
            workers = [OcrWorker(), OcrWorker()]
            try:
                for sample in range(samples + 1):
                    for variant in (sample % 2, 1 - sample % 2):
                        started = time.perf_counter()
                        result = workers[variant].recognize(upscaled(region) if variant else region)
                        elapsed = (time.perf_counter() - started) * 1000
                        if sample:
                            durations[variant].append(elapsed)
                            scores[variant].append(hit_rate(result, "".join(lines)))
            finally:
                for worker in workers:
                    worker.close()
            recall = [sum(group) / len(group) for group in scores]
            p95 = [sorted(group)[ceil(0.95 * len(group)) - 1] for group in durations]
            rates.append((recall, p95))
            print(json.dumps({"points": points, "columns": columns, "render_dpi": dpi,
                              "monitor_dpi": monitor_dpi, "recall": recall, "p95_ms": p95}), flush=True)
    passes = (all(recall[1] >= recall[0] and p95[1] <= 1.1 * p95[0] for recall, p95 in rates)
              and sum(recall[1] - recall[0] for recall, _ in rates) > 0)
    print(json.dumps({"native_regions": len(rates), "warm_samples_per_variant": samples,
                      "zoom_gate_passed": passes}), flush=True)


def compare_scaling(samples):
    synthetic = []
    for dense in (False, True):
        png, _, _ = fixture_frame(dense)
        synthetic.append((f"synthetic-{dense}", png, "OCR WORKER SYNTHETIC FRAME"))
    # A small mixed-text image ensures the proposed resize is also exercised on synthetic text.
    image = Image.new("RGB", (460, 100), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("msyh.ttc", 12)
    for row, line in enumerate(NATIVE_TEXT):
        draw.text((10, 10 + row * 24), line, fill="black", font=font)
    png = BytesIO()
    image.save(png, "PNG")
    image.close()
    expected = "".join(NATIVE_TEXT)
    synthetic.append(("synthetic-small-mixed", png.getvalue(), expected))
    native = []
    for dpi, monitor_dpi, whole, region in native_frames():
        name = f"native-render-{dpi}-monitor-{monitor_dpi}"
        native.extend(((name + "-full", whole, expected), (name + "-region", region, expected)))

    def report(values):
        ordered = sorted(values)
        return {"p50_ms": round(median(ordered), 2), "p95_ms": round(ordered[ceil(.95 * len(ordered)) - 1], 2)}

    results = []
    for label, frame, truth in (*synthetic, *native):
        timings = [[], []]
        cold, accuracy, truncated = [None, None], [[], []], [0, 0]
        timeouts = [0, 0]
        workers = [OcrWorker(), OcrWorker()]
        try:
            for index in range(samples + 1):
                for variant in (index % 2, 1 - index % 2):
                    started = time.perf_counter()
                    try:
                        outcome = workers[variant].recognize(upscaled(frame) if variant else frame)
                    except OcrWorkerError as error:
                        if error.code != "ocr_timeout":
                            raise
                        timeouts[variant] += 1
                        continue
                    elapsed = (time.perf_counter() - started) * 1000
                    accuracy[variant].append(hit_rate(outcome, truth))
                    truncated[variant] += int(outcome["truncated"])
                    if index:
                        timings[variant].append(elapsed)
                    else:
                        cold[variant] = round(elapsed, 2)
        finally:
            for worker in workers:
                worker.close()
        results.append({"sample": label, "eligible_for_2x": upscaled(frame) != frame,
                        "hit_rate": [round(min(scores), 4) if scores else None for scores in accuracy],
                        "cold_ms": cold, "warm": [report(values) if values else None for values in timings],
                        "timeouts": timeouts, "truncated": truncated})
    print(json.dumps(results, indent=2), flush=True)


def verify_frame(dense, png, width, height):
    started = time.monotonic()
    process = subprocess.run(
        [sys.executable, "-I", "-B", str(WORKER_PATH)],
        input=png, capture_output=True, timeout=16, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    elapsed = time.monotonic() - started
    assert process.returncode == 0, process.returncode
    result = json.loads(process.stdout)
    assert result.keys() == {"words", "truncated", "detected_lines", "recognized_lines"}
    assert result["truncated"] is dense
    assert 0 < result["recognized_lines"] <= min(24, result["detected_lines"])
    assert (result["detected_lines"] > 24) is dense
    assert 0 < len(result["words"]) <= 150
    assert any("OCR" in text for text, _, _ in result["words"])
    for _, score, (left, top, right, bottom) in result["words"]:
        assert 0 <= score <= 1 and 0 <= left < right <= width and 0 <= top < bottom <= height
    print(
        f"{'Dense' if dense else 'Sparse'} one-shot completed in {elapsed:.2f}s, "
        f"{result['recognized_lines']} of {result['detected_lines']} lines, "
        f"{len(result['words'])} boxes, partial={result['truncated']}."
    )
    return result


def verify_reuse(sparse, dense, sparse_expected, dense_expected):
    worker = OcrWorker(idle_seconds=1)
    try:
        for label, image, expected in (
            ("Cold sparse", sparse, sparse_expected),
            ("Warm sparse", sparse, sparse_expected),
            ("Warm dense", dense, dense_expected),
            ("Sparse after dense", sparse, sparse_expected),
        ):
            started = time.monotonic()
            assert worker.recognize(image) == expected
            print(f"{label} completed in {time.monotonic() - started:.2f}s with identical boxes and scores.")
        process = worker._process
        assert process and process.poll() is None and worker._jobs == 4
        process.wait(timeout=5)
        assert worker.recognize(sparse) == sparse_expected
        assert worker._process is not process
        restarted = worker._process
    finally:
        worker.close()
    assert restarted.poll() is not None and worker._process is None


def verify_interrupts(sparse, expected):
    running = []
    popen = subprocess.Popen

    def track_process(*args, **kwargs):
        result = popen(*args, **kwargs)
        running.append(result)
        return result

    for expected_code, timeout, cancel_after in (
        ("ocr_timeout", 0.15, None),
        ("ocr_cancelled", 8, 0.15),
    ):
        worker = OcrWorker(timeout_seconds=timeout)
        started = time.monotonic()
        cancelled = None if cancel_after is None else lambda: time.monotonic() - started > cancel_after
        try:
            try:
                with patch("gemini_computer_use.ocr_worker.subprocess.Popen", side_effect=track_process):
                    worker.recognize(sparse, cancelled=cancelled)
            except OcrWorkerError as error:
                assert error.code == expected_code
            else:
                raise AssertionError("OCR child ignored its bounded wait")
            previous = running[-1]
            assert previous.poll() is not None and worker._process is None
            if cancel_after is not None:
                assert worker.recognize(sparse) == expected and worker._process is not previous
        finally:
            worker.close()


def verify_owner_exit():
    owner = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", "import os,time; print(os.getpid(),flush=True); time.sleep(20)"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    child = None
    try:
        owner_pid = int(owner.stdout.readline())
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", str(WORKER_PATH), "--serve", str(owner_pid)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        # Keep the pipe open independently of the simulated owner.
        time.sleep(0.75)
        owner.kill()
        owner.wait(timeout=3)
        assert child.wait(timeout=3) == 4
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=3)
        owner.stdout.close()
        if child is not None:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
            child.stdin.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-scaling", action="store_true")
    parser.add_argument("--native-region-gate", action="store_true")
    parser.add_argument("--winrt-native", action="store_true")
    parser.add_argument("--samples", type=int, choices=range(2, 16), default=5)
    options = parser.parse_args()
    if options.winrt_native:
        compare_winrt_native(options.samples)
        raise SystemExit(0)
    if options.native_region_gate:
        compare_native_regions()
        raise SystemExit(0)
    if options.compare_scaling:
        compare_scaling(options.samples)
        raise SystemExit(0)
    verify_detection_order()
    sparse = fixture_frame(False)
    dense = fixture_frame(True)
    first = verify_frame(False, *sparse)
    second = verify_frame(True, *dense)
    verify_reuse(sparse[0], dense[0], first, second)
    verify_interrupts(sparse[0], first)
    verify_owner_exit()
