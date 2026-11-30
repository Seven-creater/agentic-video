"""Independently read silent relationships and audible speaker turns after first cuts freeze."""

import argparse
import os
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from omni_story.agent.first_cut_receipts import production_audit
from omni_story.agent.recorded_edit import read
from omni_story.agent.session import digest
from omni_story.agent.source_frames import ff, stream_hash
from omni_story.agent.turn_watch import watch
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json


def run(root, groups, focus, server):
    task = read(root / "task.json")
    cues = task["cues"]
    indices = [i for i, c in enumerate(cues) if focus in c["text"]]
    if len(indices) != 1:
        raise ValueError("焦点需唯一对应一条录音")
    idx = indices[0]
    a = cues[max(0, idx - 2)]["speech"][0] // 1600
    b = (cues[idx]["speech"][1] + 1599) // 1600
    mask = "scale=640:360,drawbox=x=0:y=ih*0.76:w=iw:h=ih*0.24:color=black:t=fill"
    os.environ["DASHSCOPE_API_KEY"] = read(server.with_name("credentials.json"))[
        "DASHSCOPE_API_KEY"
    ]
    aliases = {
        f"P{i}": label for i, label in enumerate(sorted(task["cast"].values()), 1)
    }
    prompt_silent = (
        "独立看整条静音动画。先自由描述开头和结尾各是谁跟谁实际交流、通过什么行为判断，"
        "再分别填主要互动双方的外观码，以及在两段都作为主要谈话人的角色。两段可能相同、不同或看不清；"
        "偶尔经过或仅并列出镜的角色单列。外观图例 "
        + str(aliases)
        + '。返回 JSON {"observed":"按段描述及依据","first":["外观码"],"last":["外观码"],'
        '"both":["外观码"],"incidental":"偶然出现或不确定处"}。'
    )
    prompt_audio = (
        "这是一段带声动画。听实际对话，按顺序复述每一小句，逐句写听到的词、谁在说、谁在听，"
        "用自然外观描述说者和具体可见依据。同一人也可能连续说几小句。归属不清楚写未知，"
        '不抄画面文字。输出 JSON {"turns":[{"words":"听到的词","speaker":"外观或未知",'
        '"listener":"外观或未知","evidence":"画面和声音依据"}]}。'
    )
    review = root / "blind"
    review.mkdir(exist_ok=True)
    for group in groups:
        write_json(root / group / "model-audit.json", production_audit(root, group))
    jobs = []
    key = {}
    for g in groups:
        target = root / g / "editor"
        film = target / "film.mp4"
        verified = read(target / "verified.json")
        if (
            verified["aac"] != stream_hash(root / task["audio"], "a")
            or verified["frames"] != task["frames"]
        ):
            raise ValueError("盲评输入音轨或总帧数不一致")
        sha = sha256_file(film)
        media_id = digest([sha, g, "blind"])[:14]
        folder = review / media_id
        folder.mkdir(exist_ok=True)
        key[media_id] = {"group": g, "film_sha256": sha}
        silent = folder / "silent.mp4"
        clip = folder / "audio.mp4"
        if not silent.exists():
            ff(
                "-i",
                film,
                "-vf",
                mask,
                "-an",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-crf",
                "20",
                silent,
            )
        if not clip.exists():
            ff(
                "-i",
                film,
                "-vf",
                f"trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS," + mask,
                "-af",
                f"atrim=start_sample={a * 1600}:end_sample={b * 1600},asetpts=PTS-STARTPTS",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-crf",
                "19",
                "-c:a",
                "aac",
                clip,
            )
        for i in range(3):
            jobs.extend(
                [
                    (folder, f"silent-{i + 1}", silent, prompt_silent, 8),
                    (folder, f"audio-{i + 1}", clip, prompt_audio, 12),
                ]
            )
    write_json(
        review / "locked.json",
        {"films": key, "aliases": aliases, "focus_context_frames": [a, b]},
    )
    random.Random(63721).shuffle(jobs)

    def judge(job):
        folder, name, media, prompt, fps = job
        response = watch(folder, name, media, prompt, fps)
        write_json(folder / (name + ".readout.json"), response)

    with ThreadPoolExecutor(3) as ex:
        list(ex.map(judge, jobs))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--groups", nargs="+", required=True)
    p.add_argument("--focus", required=True)
    p.add_argument("--server", type=Path, required=True)
    args = p.parse_args()
    run(args.root.resolve(), args.groups, args.focus, args.server.resolve())
