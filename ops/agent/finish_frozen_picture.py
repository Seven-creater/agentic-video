"""Export a frozen 30-fps edit with the full raster and localized burned-caption repair.

The current detector profile targets the white, outlined lower subtitles in the
animation library. A macOS worker can run Vision locally. Other workers can use
the same detector's frame-indexed OCR artifact, bound to the input video hash.
"""

import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from omni_story.agent.source_frames import framecount, stream_hash
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json


def caption_rectangles(rows):
    # Vision boxes are relative to its region of interest, with a top-left origin.
    result = []
    for row in rows:
        x = 0.03 + 0.94 * row["x"]
        y = 0.66 + 0.34 * row["y"]
        w, h = 0.94 * row["w"], 0.34 * row["h"]
        text = row["text"]
        if text.strip("xX×Ｘ0123456789圓円元¥￥ $.,") == "":
            continue
        if not 0.84 < y + h / 2 < 0.973 or not 0.010 < h < 0.112:
            continue
        if not any(
            "\u3040" <= c <= "\u30ff" or "\u3400" <= c <= "\u9fff" for c in text
        ):
            continue
        if 0.26 < x + w / 2 < 0.74:
            half = max(0.5 - x, x + w - 0.5) * 1.56 + 0.028
            result.append(
                (
                    max(0, 0.5 - half),
                    max(0.834, min(0.858, y - 0.014)),
                    min(1, 0.5 + half),
                    0.974,
                )
            )
        else:
            result.append(
                (
                    max(0, x - 0.024),
                    y - 0.011,
                    min(1, x + w + 0.024),
                    min(0.98, y + h + 0.014),
                )
            )
    return result


def detect(source, settings, temp):
    if "ocr_artifact" in settings:
        artifact = json.loads(Path(settings["ocr_artifact"]).read_text())
        if artifact["video_sha256"] != sha256_file(source):
            raise ValueError("字幕观察不属于当前冻结成片")
        return artifact["frames"]
    script = Path(__file__).with_name("subtitle_boxes.swift")
    helper = temp / "detector"
    subprocess.run(["swiftc", str(script), "-o", str(helper)], check=True)
    boxes = temp / "boxes.json"
    subprocess.run([str(helper), str(source), str(boxes)], check=True)
    return json.loads(boxes.read_text())


def erase(frame, rects, net):
    import cv2
    import numpy as np

    h, w = frame.shape[:2]
    allowed = np.zeros((h, w), np.uint8)
    for x, y, right, bottom in rects:
        allowed[int(y * h) : int(bottom * h) + 1, int(x * w) : int(right * w) + 1] = 255
    if not allowed.any():
        return None
    left, top, wide, high = cv2.boundingRect(allowed)
    chip = frame[top : top + high, left : left + wide]
    gray = cv2.cvtColor(chip, cv2.COLOR_BGR2GRAY)

    def kernel(d):
        n = max(3, round(d * w / 1280) | 1)
        return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n))

    bright = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, kernel(9))
    dark = cv2.erode(gray, kernel(7))
    contrast = gray.astype(np.int16) - dark
    color_range = chip.max(2).astype(np.int16) - chip.min(2)
    ink = ((bright > 24) & (gray > 135) & (contrast > 48) & (color_range < 68)).astype(
        np.uint8
    )
    mask = np.zeros((h, w), np.uint8)
    mask[top : top + high, left : left + wide] = cv2.dilate(ink, kernel(11))
    mask[allowed == 0] = 0
    if not mask.any():
        return None
    x, y, mw, mh = cv2.boundingRect(mask)
    size = max(round(w * 0.18), mw + round(0.055 * w), mh * 3)
    left = max(0, min(w - size, x + (mw - size) // 2))
    bottom = min(h, y + mh + max(round(0.035 * w), mh))
    top = max(0, bottom - min(size, round(0.6 * h)))
    roi = frame[top:bottom, left : min(w, left + size)]
    local = mask[top:bottom, left : min(w, left + size)]
    ratio = min(512 / roi.shape[0], 512 / roi.shape[1])
    dims = (max(1, round(roi.shape[1] * ratio)), max(1, round(roi.shape[0] * ratio)))

    def padded(arr):
        return cv2.copyMakeBorder(
            arr, 0, 512 - dims[1], 0, 512 - dims[0], cv2.BORDER_REFLECT_101
        )

    rgb = padded(cv2.resize(roi, dims))[:, :, ::-1].transpose(2, 0, 1)
    stencil = (
        padded(cv2.resize(local.astype(np.float32), dims, interpolation=cv2.INTER_AREA))
        > 0
    )
    result = net.run(
        None,
        {
            "image": np.ascontiguousarray(rgb[None], np.float32) / 255,
            "mask": stencil[None, None].astype(np.float32),
        },
    )[0][0]
    fill = np.clip(
        result.transpose(1, 2, 0)[: dims[1], : dims[0], ::-1], 0, 255
    ).astype(np.uint8)
    fixed = cv2.resize(
        fill, (roi.shape[1], roi.shape[0]), interpolation=cv2.INTER_CUBIC
    )
    roi[local > 0] = fixed[local > 0]
    return mask > 0


def finish(source, target, lengths, settings):
    import cv2
    import onnxruntime as ort
    from fractions import Fraction

    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise ValueError("保留冻结成片，另选输出文件")
    model = Path(settings["model"]).resolve()
    meta = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)]
        )
    )
    video = next(s for s in meta["streams"] if s["codec_type"] == "video")
    if (
        Fraction(video["avg_frame_rate"]) != 30
        or any(type(n) is not int or n <= 0 for n in lengths)
        or sum(lengths) != framecount(source)
    ):
        raise ValueError("此导出入口需要按原剪辑表冻结的 30 fps 成片")
    audio = next(s for s in meta["streams"] if s["codec_type"] == "audio")
    clock = str(audio["sample_rate"])
    target.parent.mkdir(parents=True, exist_ok=True)
    detector = Path(__file__).with_name("subtitle_boxes.swift")
    input_hash = sha256_file(source)
    profile = dict(
        parent_sha256=input_hash,
        cuts=lengths,
        model_sha256=sha256_file(model),
        code_sha256=sha256_file(Path(__file__)),
        detector_sha256=sha256_file(detector),
        ocr_sha256=sha256_file(settings["ocr_artifact"])
        if settings.get("ocr_artifact")
        else None,
    )
    receipt = target.with_suffix(".json")
    if receipt.is_file() and target.is_file():
        previous = json.loads(receipt.read_text())
        if previous.get("profile") == profile and previous.get(
            "output_sha256"
        ) == sha256_file(target):
            return target
    with TemporaryDirectory(dir=target.parent) as tmp:
        temp = Path(tmp)
        raw = detect(source, settings, temp)
        expected = set(range(0, sum(lengths), 3))
        if {int(n) for n in raw} != expected:
            raise ValueError("OCR 每三帧一次，记录与冻结片长度不符")
        boxes = {int(n): caption_rectangles(rows) for n, rows in raw.items()}
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        net = ort.InferenceSession(
            str(model), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        cap = cv2.VideoCapture(str(source))
        dest = temp / "output.mp4"
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{video['width']}x{video['height']}",
            "-r",
            "30",
            "-i",
            "-",
            "-i",
            str(source),
            "-map",
            "0:v",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movie_timescale",
            clock,
            "-movflags",
            "+faststart",
            str(dest),
        ]
        first = affected = 0
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as encoder:
            try:
                for length in lengths:
                    end = first + length
                    last_key = last_mask = last_pixels = None
                    for n in range(first, end):
                        ok, frame = cap.read()
                        if not ok:
                            raise ValueError(f"解码提前结束于帧 {n}")
                        nearby = [
                            r
                            for j in range(max(first, n - 20), min(end, n + 21))
                            for r in boxes.get(j, ())
                        ]
                        if nearby:
                            regions = tuple(sorted(set(nearby)))
                            band = frame[
                                int(frame.shape[0] * min(r[1] for r in regions)) :
                            ]
                            key = (regions, hashlib.blake2s(band).digest())
                            if key != last_key:
                                last_mask = erase(frame, regions, net)
                                last_key = key
                                last_pixels = (
                                    frame[last_mask].copy()
                                    if last_mask is not None
                                    else None
                                )
                            elif last_mask is not None:
                                frame[last_mask] = last_pixels
                            affected += last_mask is not None
                        encoder.stdin.write(frame.tobytes())
                    first = end
            finally:
                encoder.stdin.close()
                cap.release()
            if encoder.wait():
                raise RuntimeError("输出成片编码失败")
        if framecount(dest) != first or stream_hash(dest, "a") != stream_hash(
            source, "a"
        ):
            raise ValueError("导出改变了配音或画面帧数")
        dest.replace(target)
        write_json(
            target.with_suffix(".json"),
            dict(
                frames=first,
                subtitle_repair_frames=affected,
                profile=profile,
                output_sha256=sha256_file(target),
                method="localized-lama-v1",
            ),
        )
    return target
