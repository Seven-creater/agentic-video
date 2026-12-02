"""Score frozen source selection and finished films with the independent Qwen gateway."""

import argparse
from pathlib import Path
from omni_story.app.application.tools.actions import compact, run_lock
from omni_story.app.infrastructure.media import audio_hash, ff, read, save, sha, inspect
from omni_story.app.infrastructure.model_gateway import Gateway
from omni_story.agent.tool_contract import parse_record

RUBRIC = "独立盲评。仅根据本次附件，先自由复述能看到的事情。量表0=完全不能看出，1=少量片段支持/主要靠猜，2=部分可懂但明显混乱，3=大体清楚有少数瑕疵，4=全片清晰且一致。没有可判证据用null。不要求对齐参考演员、情绪外表或逐镜相同。返回纯JSON。"
SOURCE = (
    RUBRIC
    + '这是候选原片的静音抽样拼接，段间为采样边界。评所选素材对任务的可用性。按参考分场功能、人物连续性、人物可区分、可看出当面交流或动作，给一个0到4的selection。不要用抽样拼接处跳切扣分，也不能凭静态张嘴断定原人物讲了什么。返回 {"recall":"自由观察","selection":整数或null,"evidence":["附件秒数和具体所见"],"uncertainty":""}。'
)
FILM = (
    RUBRIC
    + '这是完整成片的低分辨率带声看片代理。画面组织（画面连续性、可辨说者、重复动作及异常切镜）给picture。剧情表达（画面和声音共同讲清了多少参考中的关系与转折）给story；仅凭原声能复述不能给高分。先写看到什么再核对目标。勿凭字幕推断嘴动，举真实时间例子。返回 {"recall":"自由观察","picture":整数或null,"story":整数或null,"evidence":["秒数和正反证据"],"uncertainty":""}。'
)


INSTRUCTION = """评估一部用动画素材和原对白改编的作品。附件是完整成片，音轨已由程序核对。给出的说者代号和对白时间是来自参考的时钟事实，转写可能有误；它们不指定哪个动画角色配哪个声音。只评画面对这些已知对白和叙事的支持度。你从画面判断谁与谁互动，问答轮换能否辨别，哪一处画面实际帮助观众理解铺垫或转折。动画人物可跨物种、服饰、场地出演；合理听者镜、物品、复用对白近景都允许。不能因为已经看到台词就给画面高分，不能因为地点和原片不同就给低分。没有可见的支持是可评分的结果。0 几乎全靠原声且画面无可辨对应；1 偶有对应，多数时候难辨人物或轮次；2 部分可辨，关键轮次或变化交代不清；3 大多数轮次和主要变化都清楚；4 角色和变化贯穿清晰。只有视频无法观看等技术原因可以弃权。输出 JSON {"visual_support":0至4的整数或null,"evidence":["成片秒数及具体可见证据","另一处秒数及所见"],"limitation":"不确定之处"}。"""


def secs(path):
    return float(
        next(v["duration"] for v in inspect(path) if v["codec_type"] == "video")
    )


def source_reel(rows, path):
    parts = []
    spans = []
    # Sample equal time per independent picked range, max 36 seconds in total.
    for k, row in enumerate(rows):
        video = Path(row["file"])
        duration = secs(video)
        take = min(4.0, 12.0 / len(rows), duration / 3.0)
        for n, a in enumerate(
            [0, max(0, (duration - take) / 2), max(0, duration - take)]
        ):
            part = path.with_name(f"{path.stem}-p{k}-{n}.mp4")
            ff(
                "-ss",
                str(a),
                "-i",
                video,
                "-t",
                str(take),
                "-an",
                "-vf",
                "fps=8,scale=480:270,setsar=1",
                "-threads",
                "2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "24",
                part,
            )
            parts.append(part)
            spans.append(
                {
                    "source_segment": k + 1,
                    "absolute": [round(row["a"] + a, 2), round(row["a"] + a + take, 2)],
                }
            )
    ls = path.with_suffix(".txt")
    ls.write_text("".join("file '" + v.name + "'\n" for v in parts))
    ff("-f", "concat", "-safe", "0", "-i", ls, "-c", "copy", path)
    return spans


def support_question(bundle):
    clock = bundle["clock"]
    names = {}

    def role(k):
        if k not in names:
            names[k] = f"角色{len(names) + 1}"
        return names[k]

    turns = [
        [
            round(row["out"][0] / clock["fps"], 2),
            round(row["out"][1] / clock["fps"], 2),
            role(row["role"]),
            row["text"],
        ]
        for row in clock["lines"]
    ]
    request = (
        INSTRUCTION
        + "\n"
        + compact(
            {
                "参考各场在场人物": [
                    [role(r) for r in s["roles"]] for s in bundle["scenes"]
                ],
                "对白列表_起秒_止秒_说者_转写": turns,
            }
        )
    )
    return request


def question(kind, bundle):
    if kind == "support":
        return support_question(bundle)
    roles = {r: f"人物{n}" for n, r in enumerate(bundle["role_key"], 1)}
    lines = bundle["clock"]["lines"]
    scenes = []
    for scene in bundle["scenes"]:
        s = {"在场角色": [roles[r] for r in scene["roles"]], "方式": scene["mode"]}
        if "first_line" in scene and "last_line" in scene:
            seq = [
                roles.get(line["role"], "其他")
                for line in lines[max(0, scene["first_line"] - 1) : scene["last_line"]]
            ]
            s["接话关系"] = [v for j, v in enumerate(seq) if j == 0 or seq[j - 1] != v][
                :12
            ]
        scenes.append(s)

    def anonymize(v):
        for r in sorted(roles, key=len, reverse=True):
            if len(r) > 1 or not r.isascii():
                v = v.replace(r, roles[r])
        return v

    goals = {"分场和人物": scenes}
    if kind == "film":
        goals["剧情线索"] = (
            anonymize(compact(bundle["gag"]))
            if bundle["gag"]
            else [r["text"] for r in lines[:: max(1, len(lines) // 8)]]
        )
    prompt = (
        (SOURCE if kind == "source" else FILM)
        + "本任务让动画人物扮演参考的角色。允许改变真实身份、布景、年代、物种、衣服、原片情绪和原本发生的事件。选材只需要找到适合演这段戏的人物与空间、交谈能力，内容可由后期配音传达；判剧情看画面是否帮助理解关系与转折。只根据功能打分。目标："
        + compact(goals)
    )
    return prompt


def judge(freeze_file, reference, destination):
    freeze = read(freeze_file)
    if not freeze.get("film"):
        raise ValueError("This run did not freeze a film")
    film = Path(freeze["film"])
    if sha(film) != freeze["film_sha"]:
        raise ValueError("Frozen film fingerprint mismatch")
    root = freeze_file.parent
    if (root / "reference-state.json").is_file() and read(reference) != read(
        root / "reference-state.json"
    ):
        raise ValueError("Reference differs from this production")
    if destination.resolve().is_relative_to(root.resolve()):
        raise ValueError(
            "Choose an independent evaluation directory outside the production run"
        )
    bundle = read(reference)
    if audio_hash(film) != bundle["clock"]["audio_sha256"]:
        raise ValueError("Frozen soundtrack differs from the reference clock")
    frames = next(v["nb_frames"] for v in inspect(film) if v["codec_type"] == "video")
    if int(frames) != bundle["clock"]["total_frames"]:
        raise ValueError("Frozen frame count differs from the reference clock")
    rows = read(root / "交付原片.json")
    with run_lock(destination):
        target = {
            "film_sha": freeze["film_sha"],
            "reference_sha": sha(reference),
            "source_sha": [r["sha256"] for r in rows],
        }
        identity = destination / "target.json"
        if identity.exists() and read(identity) != target:
            raise ValueError("Evaluation directory is bound to a different film")
        save(identity, target)
        for kind in ("source", "film", "support"):
            result = destination / (kind + ".json")
            if result.exists():
                continue
            video = destination / (kind + ".mp4")
            if kind == "source":
                if not rows:
                    raise ValueError("Selected source ranges missing")
                clips = []
                for row in rows:
                    file = root / row["file"]
                    if sha(file) != row["sha256"]:
                        raise ValueError("Selected source fingerprint mismatch")
                    clips.append({"file": file, "a": row["start"]})
                save(destination / "sampling.json", source_reel(clips, video))
            elif kind == "support":
                video = destination / "film.mp4"
                if sha(video) != read(destination / "film.json")["input_sha"]:
                    raise ValueError("Scored proxy fingerprint mismatch")
            else:
                original = film
                ff(
                    "-i",
                    original,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0",
                    "-vf",
                    "fps=8,scale=480:270",
                    "-threads",
                    "2",
                    "-c:v",
                    "libx264",
                    "-b:v",
                    "220k",
                    "-maxrate",
                    "260k",
                    "-bufsize",
                    "320k",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "48k",
                    "-movflags",
                    "+faststart",
                    video,
                )
            response = Gateway(destination).call(
                kind,
                "qwen",
                question(kind, bundle),
                [video],
                limit=1450 if kind == "support" else 1700,
            )
            score = parse_record(response["choices"][0])
            if isinstance(score, list) and len(score) == 1:
                score = score[0]
            fields = {
                "source": ("selection",),
                "film": ("picture", "story"),
                "support": ("visual_support",),
            }[kind]
            for key in fields:
                value = score[key]
                if value is not None and (
                    type(value) is not int or not 0 <= value <= 4
                ):
                    raise ValueError(f"Invalid score for {key}")
            save(
                result,
                {
                    "score": score,
                    "usage": response.get("usage"),
                    "input_sha": sha(video),
                },
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freeze", type=Path, required=True)
    parser.add_argument("--reference-state", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    judge(args.freeze.resolve(), args.reference_state, args.out.resolve())


if __name__ == "__main__":
    main()
