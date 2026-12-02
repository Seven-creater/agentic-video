"""Verified media and change-scoped evidence for fixed-dialogue edits."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from media_tools import audio_hash, ff, inspect, read, save, sha


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def video(path):
    return next(s for s in inspect(path, timeout=30) if s["codec_type"] == "video")


def load_inputs(config, root):
    cfg = read(config)
    reference, audio, clock_file = (
        Path(cfg[k]).resolve(strict=True) for k in ("reference", "audio", "clock")
    )
    clock = read(clock_file)
    if (
        clock["fps"] != 30
        or clock["source_sha256"] != sha(reference)
        or clock["audio_sha256"] != audio_hash(audio, timeout=120)
    ):
        raise ValueError("参考、固定声轨或分句时钟的指纹不匹配")
    total = clock["total_frames"]
    if not clock["lines"] or any(
        not 0 <= x["out"][0] < x["out"][1] <= total for x in clock["lines"]
    ):
        raise ValueError("分句时钟越界")
    sources = {}
    for item in cfg["sources"]:
        source, clean = (
            Path(item[k]).resolve(strict=True) for k in ("path", "picture")
        )
        info = video(clean)
        count = int(info["nb_frames"])
        original = video(source)
        if (
            info["r_frame_rate"] != "30/1"
            or original["r_frame_rate"] != "30/1"
            or int(original["nb_frames"]) != count
        ):
            raise ValueError("原片与剪辑用画面的30fps帧映射不一致")
        facts = read(Path(item["evidence"]))
        source_hash = sha(source)
        if facts["source_sha"] != source_hash or facts["source_frames"] != count:
            raise ValueError("说话区间不属于这份原片")
        if item["id"] in sources:
            raise ValueError("源片ID重复")
        sources[item["id"]] = {
            "path": str(source),
            "picture": str(clean),
            "sha": source_hash,
            "picture_sha": sha(clean),
            "frames": count,
            "slots": [
                {k: s[k] for k in ("id", "a", "b", "band")} for s in facts["slots"]
            ],
            "description": item.get("description", ""),
        }
    if not sources:
        raise ValueError("缺少选定素材")
    manifest = {
        "reference": str(reference),
        "reference_sha": sha(reference),
        "audio": str(audio),
        "audio_hash": clock["audio_sha256"],
        "clock_sha": sha(clock_file),
        "total": total,
        "lines": clock["lines"],
        "sources": sources,
    }
    path = root / "inputs.json"
    if path.exists() and read(path) != manifest:
        raise ValueError("任务输入已变更，请新建运行目录")
    save(path, manifest)
    return manifest


def cached_film(root, key, identity, produce):
    folder = root / "media"
    folder.mkdir(exist_ok=True)
    movie = folder / (key + ".mp4")
    receipt = folder / (key + ".json")
    staged = folder / (key + ".prepared.mp4")
    if receipt.is_file():
        rec = read(receipt)
        if rec["identity"] != identity:
            raise ValueError("媒体版本与调用不一致")
        if movie.is_file() and sha(movie) == rec["sha256"]:
            return movie
        if staged.is_file() and sha(staged) == rec["sha256"]:
            staged.replace(movie)
            return movie
    with TemporaryDirectory(dir=folder) as temp:
        work = Path(temp) / "out.mp4"
        produce(work)
        if not work.is_file() or not work.stat().st_size:
            raise ValueError("媒体写入为空")
        file_sha = sha(work)
        work.replace(staged)
        save(receipt, {"identity": identity, "sha256": file_sha})
        staged.replace(movie)
    return movie


def excerpt(root, file, identity, a, b, fps=12):
    key = digest([identity, a, b, fps])

    def produce(out):
        ff(
            "-ss",
            a / 30,
            "-i",
            file,
            "-t",
            (b - a) / 30,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            f"fps={fps},scale=640:-2",
            "-c:v",
            "libx264",
            "-threads",
            2,
            "-preset",
            "veryfast",
            "-crf",
            21,
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            out,
            timeout=max(120, (b - a) / 30 * 10),
        )

    return cached_film(root, "watch-" + key, key, produce)


def render(root, inputs, cuts):
    identity = digest(
        [
            inputs["audio_hash"],
            [(s["picture_sha"], k) for k, s in inputs["sources"].items()],
            cuts,
        ]
    )

    def produce(out):
        source_ids = list(inputs["sources"])
        args = []
        for key in source_ids:
            args.extend(["-i", inputs["sources"][key]["picture"]])
        args.extend(["-i", inputs["audio"]])
        filters = []
        pos = 0
        for n, c in enumerate(cuts):
            end = c["start"] + c["end"] - pos
            idx = source_ids.index(c["source"])
            filters.append(
                f"[{idx}:v]trim=start_frame={c['start']}:end_frame={end},setpts=PTS-STARTPTS,scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1[v{n}]"
            )
            pos = c["end"]
        filters.append(
            "".join(f"[v{i}]" for i in range(len(cuts)))
            + f"concat=n={len(cuts)}:v=1:a=0[v]"
        )
        ff(
            *args,
            "-filter_complex_threads",
            2,
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[v]",
            "-map",
            f"{len(source_ids)}:a:0",
            "-c:a",
            "copy",
            "-c:v",
            "libx264",
            "-threads",
            3,
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            17,
            "-movflags",
            "+faststart",
            out,
            timeout=max(180, inputs["total"] / 30 * 20),
        )
        if (
            int(video(out)["nb_frames"]) != inputs["total"]
            or audio_hash(out, timeout=120) != inputs["audio_hash"]
        ):
            raise RuntimeError("渲染的帧数或原始声轨校验失败")

    return cached_film(root, "cut-" + identity, identity, produce)
