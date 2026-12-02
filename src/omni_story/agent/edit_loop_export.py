"""Export synchronized comparisons with the actual audio streams of both versions."""

import argparse
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont

from . import media
from .recorded_edit import read


def panel(state, label, font_file, out):
    w, h = 768, 432
    count = sum(c["frames"] for c in state["cuts"])
    font = ImageFont.truetype(str(font_file), 22)
    heading = ImageFont.truetype(str(font_file), 21)
    dec = subprocess.Popen(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            state["film"],
            "-map",
            "0:v:0",
            "-vf",
            f"scale={w}:{h}",
            "-an",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
    )
    enc = subprocess.Popen(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h + 38}",
            "-r",
            "30",
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-crf",
            "17",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            str(out),
        ],
        stdin=subprocess.PIPE,
    )
    try:
        for frame in range(count):
            buf = dec.stdout.read(w * h * 3)
            if len(buf) != w * h * 3:
                raise ValueError("视频实际帧数不足")
            canvas = Image.new("RGB", (w, h + 38), "#17191e")
            canvas.paste(Image.frombytes("RGB", (w, h), buf), (0, 38))
            draw = ImageDraw.Draw(canvas)
            draw.text((16, 6), label, font=heading, fill="white")
            for cue in state["cues"]:
                if (
                    cue["speech_start_sample"]
                    <= frame * 1600
                    < cue["speech_start_sample"] + cue["speech_samples"]
                ):
                    txt = cue["text"]
                    lines = [txt[i : i + 25] for i in range(0, len(txt), 25)]
                    for j, line in enumerate(lines):
                        draw.text(
                            (w / 2, h + 27 - 26 * (len(lines) - 1 - j)),
                            line,
                            font=font,
                            anchor="ms",
                            fill="white",
                            stroke_width=2,
                            stroke_fill="black",
                        )
                    break
            enc.stdin.write(canvas.tobytes())
        if dec.stdout.read(1):
            raise ValueError("视频实际帧数超过时间线")
    finally:
        enc.stdin.close()
        dec.stdout.close()
        ed = enc.wait()
        dd = dec.wait()
    if ed or dd:
        raise RuntimeError("并排预览渲染失败")


def compare_films(left, right, labels, dest, font):
    with TemporaryDirectory(dir=dest.parent) as directory:
        root = Path(directory)
        for i, (state, label) in enumerate(zip((left, right), labels, strict=True)):
            panel(state, label, font, root / f"{i}.mp4")
        pair = root / "pair.mp4"
        media.ff(
            "-i",
            root / "0.mp4",
            "-i",
            root / "1.mp4",
            "-i",
            right["film"],
            "-i",
            left["film"],
            "-filter_complex",
            "[0:v][1:v]hstack=inputs=2[v]",
            "-map",
            "[v]",
            "-map",
            "2:a:0",
            "-map",
            "3:a:0",
            "-c:v",
            "libx264",
            "-threads",
            2,
            "-crf",
            18,
            "-preset",
            "veryfast",
            "-c:a",
            "copy",
            "-disposition:a:0",
            "default",
            "-disposition:a:1",
            "0",
            "-metadata:s:a:0",
            "handler_name=" + labels[1],
            "-metadata:s:a:1",
            "handler_name=" + labels[0],
            "-movflags",
            "+faststart",
            pair,
        )
        media.ff("-xerror", "-i", pair, "-map", "0:v", "-map", "0:a", "-f", "null", "-")
        pair.replace(dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--result", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--font", type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    result = read(args.result)
    baseline = result["baseline"]
    picture = result["winners"]["picture"]
    dialogue = result["winners"]["dialogue"]
    for name, left, right, labels in [
        ("原版与最终版", baseline, dialogue, ("改前", "剪辑与对白修改后")),
        ("固定原配音", baseline, picture, ("改前", "只改画面 · 同一音轨")),
        ("带声修改", picture, dialogue, ("只改画面之后", "带声改对白和剪点之后")),
    ]:
        compare_films(left, right, labels, args.out / (name + "_并排.mp4"), args.font)


if __name__ == "__main__":
    main()
