"""Iteratively recut a completed visual_story using its frozen, viewed scene pool."""

import argparse
import json
import os
import sqlite3
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path

from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from . import media
from .edit_review import observe
from .footage import Footage
from .recorded_edit import Decisions, read
from .session import Session, digest
from .visual_story import filmstrip, source_rows


def event(root, name, args, fn):
    """Log each logical tool execution independently of provider attempts."""
    key = digest([name, args])
    folder = root / "tools"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (key + ".json")
    if path.exists() and (saved := read(path)).get("status") == "done":
        return saved["result"]
    row = {"name": name, "args": args, "started": time.time(), "status": "running"}
    write_json(path, row)
    try:
        value = fn()
    except Exception as exc:
        write_json(path, {**row, "status": "error", "reason": str(exc)[:500]})
        raise
    write_json(
        path,
        {
            **row,
            "status": "done",
            "result": value,
            "elapsed": round(time.time() - row["started"], 3),
        },
    )
    return value


def audio_hash(film):
    return (
        media.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                film,
                "-map",
                "0:a:0",
                "-c",
                "copy",
                "-f",
                "hash",
                "-hash",
                "sha256",
                "-",
            ]
        )
        .decode()
        .strip()
    )


def load_parent(parent):
    result = read(parent / "visual-story-result.json")
    selected = read(parent / "selected-picture.json")
    if sha256_file(result["path"]) != result["sha256"]:
        raise ValueError("父版文件指纹不符")
    uri = (parent / "session.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute(
            "SELECT value FROM state WHERE name=?", ("manifest",)
        ).fetchone()
    if not row:
        raise ValueError("缺少父会话素材清单")
    manifest = json.loads(row[0])
    if (
        sha256_file(Path(manifest["library"]) / "scene_pick/scenes.json")
        != manifest["library_index_sha256"]
    ):
        raise ValueError("素材库版本与父片不一致")
    observed = read(parent / "observed-sources.json")
    scene_ids = {c["shot"].split(":")[0] for c in selected["board"]["cuts"]}
    sources = source_rows(Footage(Path(manifest["library"])), sorted(scene_ids))
    evidence = {k: v for k, v in observed.items() if k in sources}
    cuts = [
        {k: c[k] for k in ("shot", "offset", "frames")}
        for c in selected["board"]["cuts"]
    ]
    cues = []
    for i, c in enumerate(result["script"]["cues"], 1):
        cues.append(
            {
                "id": i,
                "role": c["role"],
                "text": c["text"],
                "a": c["start_frame"],
                "b": c["end_frame"],
                "speech_start_sample": c["speech_start_sample"],
                "speech_samples": c["speech_samples"],
            }
        )
    origins = {
        k: [sources[k]["source_sha"], round(sources[k]["start"] * 30)] for k in evidence
    }
    protected = []
    for cut in selected["board"]["cuts"]:
        if cut.get("once"):
            source, start = origins[cut["shot"]]
            first = start + cut["offset"]
            protected.append([source, first, first + cut["frames"]])
    initial = {
        "action_limits": {"origins": origins, "protected": protected},
        "film": result["path"],
        "sha": result["sha256"],
        "cuts": cuts,
        "cues": cues,
        "audio_hash": audio_hash(result["path"]),
    }
    return (
        initial,
        sources,
        evidence,
        selected["board"]["cast"],
        result["script"]["voices"],
        manifest,
    )


def portion(cuts, start, end):
    out, cur = [], 0
    for c in cuts:
        a, b = max(start, cur), min(end, cur + c["frames"])
        if a < b:
            out.append({**c, "offset": c["offset"] + a - cur, "frames": b - a})
        cur += c["frames"]
    return out


def check_action_replay(cuts, limits):
    for source, begin, end in limits.get("protected", []):
        seen = []
        for index, cut in enumerate(cuts, 1):
            origin, start = limits["origins"][cut["shot"]]
            pos = start + cut["offset"]
            a, b = max(begin, pos), min(end, pos + cut["frames"])
            if origin != source or a >= b:
                continue
            for left, right, previous in seen:
                if a < right and b > left:
                    raise ValueError(
                        f"第{index}刀 {cut['shot']} 的段内帧 [{max(a, left) - start},{min(b, right) - start}) 与第{previous}刀重放同一段一次性动作，请换其他源区间"
                    )
            seen.append((a, b, index))


def compile_patch(raw, state, limits, phase, cast):
    """Splices use the parent coordinate system; unchanged samples and frames stay put."""
    total = sum(c["frames"] for c in state["cuts"])
    cursor, out = 0, []
    for block in raw["splices"]:
        a, b = block["from"], block["to"]
        if type(a) is not int or type(b) is not int or not cursor <= a < b <= total:
            raise ValueError("from/to 必须是父片内顺序不重叠的整数帧，[from,to)")
        out.extend(portion(state["cuts"], cursor, a))
        remaining = b - a
        for row in block["use"]:
            k, off = row["shot"], row["offset"]
            n = row.get("frames", remaining)
            if (
                type(off) is not int
                or type(n) is not int
                or n <= 0
                or not 0 <= off
                or k not in limits
            ):
                raise ValueError("替换项要用给定镜号和非负整数源入帧")
            if n > remaining or off + n > limits[k]:
                raise ValueError(
                    f"{k} 从{off}起只可用{limits[k] - off}帧，当前还需填{remaining}帧"
                )
            out.append({"shot": k, "offset": off, "frames": n})
            remaining -= n
        if remaining:
            raise ValueError(
                f"替换区间还差{remaining}帧；最后一段可省略frames以自动填满"
            )
        cursor = b
    out.extend(portion(state["cuts"], cursor, total))

    # Splitting an unchanged cut does not count as an edit.
    def joined(rows):
        merged = []
        for r in rows:
            if (
                merged
                and merged[-1]["shot"] == r["shot"]
                and merged[-1].get("framing", [0, 0, 100])
                == r.get("framing", [0, 0, 100])
                and merged[-1]["offset"] + merged[-1]["frames"] == r["offset"]
            ):
                merged[-1]["frames"] += r["frames"]
            else:
                merged.append(dict(r))
        return merged

    check_action_replay(out, state.get("action_limits", {}))
    changes = raw.get("lines", [])
    if phase == "picture" and changes:
        raise ValueError("固定配音阶段不可改任何一句")
    cues = [dict(c) for c in state["cues"]]
    seen = set()
    for edit in changes:
        i = edit["id"]
        if type(i) is not int or i in seen or not 1 <= i <= len(cues):
            raise ValueError("台词 id 无效或重复")
        seen.add(i)
        c = cues[i - 1]
        if edit["role"] not in cast or not isinstance(edit["text"], str):
            raise ValueError("须用原演员；空字符串表示留白")
        c.update(
            role=edit["role"],
            text=edit["text"].strip(),
            a=edit.get("from", c["a"]),
            b=edit.get("to", c["b"]),
        )
    last = 0
    for c in cues:
        if (
            type(c["a"]) is not int
            or type(c["b"]) is not int
            or not last <= c["a"] < c["b"] <= total
        ):
            raise ValueError("语音窗口应按顺序非重叠")
        last = c["b"]
    if joined(out) == joined(state["cuts"]) and cues == state["cues"]:
        raise ValueError("没有实际修改；请选择影响问题段的剪点")
    if not raw.get("why"):
        notes = [block.get("why") for block in raw["splices"]]
        if not notes or not all(
            isinstance(note, str) and note.strip() for note in notes
        ):
            raise ValueError("在最外层 why 或各 splices 项的 why 中说明修改假设")
        raw = {**raw, "why": " ".join(notes)}
    return {"cuts": joined(out), "cues": cues, "plan": raw}


def blind(root, state, independent=False):
    def see(silent):
        name = "mute" if silent else "sound"
        return event(
            root,
            "view_" + name,
            [state["sha"], independent],
            lambda: observe(
                root / "views", state["film"], silent, independent=independent
            ),
        )

    with ThreadPoolExecutor(2) as pool:
        mute, sound = pool.map(see, [True, False])
    return {"mute": mute, "sound": sound}


def decide(root, server, phase, current, observations, evidence, cast, previous):
    folder = root
    model = Decisions(folder, server)
    limits = {k: v["frames"] for k, v in evidence.items()}
    clock = 0
    cuts = []
    for c in current["cuts"]:
        cuts.append([clock, clock + c["frames"], c["shot"], c["offset"]])
        clock += c["frames"]
    catalog = {k: [v["frames"], v["action"]] for k, v in evidence.items()}
    # This is existing viewing evidence from the frozen pool, not a fresh global search.
    receipts = {v["receipt"]: v["observation"] for v in evidence.values()}
    directive = (
        "录音、声音顺序、时长全部固定，只调整画面。让交接与反应清楚，把强反应放在引起它的动作之后。"
        if phase == "picture"
        else "依据刚刚带声实看的问题，同时改对白和剪点。让主要双方问、答、追问及回应真正接续，别用一方连续追问替另一方作答。稳定说听镜可复用，动作不重播。收在有表演的一拍。"
    )
    task = (
        directive
        + "只提交局部改动，保住清楚的开场和当事人。角色必须来自当前演员，排除不相干角色。画面可留听者或同框；声音与刀不必同起。提交JSON对象，why简述哪一秒的问题和修改假设。splices为按父片入点排序的不重叠修改，每项含from、to（输出绝对整数帧）以及use（数组，每项shot为真实镜号、offset为镜内入帧、frames为使用帧数；最后一项可不写frames）。总长保持不变。lines数组每项id、role、text，只列改动的语音。必要时from/to调语音窗口；空text留白。固定音轨时lines为空。每秒30帧。少量有效修改即可。"
    )
    inp = {
        "cast": cast,
        "clock": cuts,
        "speech": [
            [c["id"], c["a"], c["b"], c["role"], c["text"]] for c in current["cues"]
        ],
        "viewer": observations,
        "available_frames_and_actions": catalog,
        "source_views": list(receipts.values()),
        "previous_outcome": previous,
    }

    def validate(raw):
        edit = compile_patch(raw, current, limits, phase, cast)
        if (
            previous
            and previous.get("pending_edit")
            and edit["cuts"] == current["cuts"]
        ):
            raise ValueError("本轮要实际试剪一处画面，修改项只有台词时无法检验剪点")
        return edit

    return model.ask("edit", task, inp, validate, budget=4500)


def utterance(bank, voice, role, text):
    cached = (bank / "voices" / (digest([voice, text]) + ".wav")).is_file()
    binding = {
        "cast": {role: {"voice": voice}},
        "lines": [{"role": role, "text": text}],
    }
    return {**media.dub_lines(bank, binding, {})[0], "cached": cached}


def speech_mix(root, bank, server, state, cues, voices):
    import numpy as np

    from omni_story.library.audio_render import SAMPLE_RATE

    # Keep the parent PCM for unedited dialogue, including its original spacing.
    base = Path(state.get("wav", str(Path(state["film"]).with_name("dialogue.wav"))))
    changes = [
        (old, new)
        for old, new in zip(state["cues"], cues, strict=True)
        if any(old[k] != new[k] for k in ("text", "role", "a", "b"))
    ]
    if not changes:
        return None
    with wave.open(str(base), "rb") as original:
        if (
            original.getframerate(),
            original.getsampwidth(),
            original.getnchannels(),
        ) != (SAMPLE_RATE, 2, 2):
            raise ValueError("父会话对白须使用 visual_story 输出的双声道 48 kHz PCM16")
        samples = (
            np.frombuffer(original.readframes(original.getnframes()), dtype="<i2")
            .reshape(-1, 2)
            .copy()
        )
    for old, _ in changes:
        i = old["speech_start_sample"]
        samples[i : i + old["speech_samples"]] = 0
    model = Decisions(root, server)
    for _, c in changes:
        span = (c["b"] - c["a"]) / 30
        for attempt in range(3):
            if not c["text"]:
                c.update(speech_start_sample=c["a"] * 1600, speech_samples=0)
                break
            text = c["text"]
            voice = voices[c["role"]]

            line = event(
                root,
                "get_utterance",
                [voice, text],
                partial(utterance, bank, voice, c["role"], text),
            )
            if line["seconds"] <= span * 1.12:
                n = (c["b"] - c["a"]) * 1600
                tempo = max(1, line["seconds"] / span)
                pcm = media.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-i",
                        line["path"],
                        "-af",
                        f"atempo={tempo:.7f}",
                        "-f",
                        "f32le",
                        "-ar",
                        SAMPLE_RATE,
                        "-ac",
                        1,
                        "-",
                    ]
                )
                v = np.frombuffer(pcm, dtype="<f4")
                if len(v) > n:
                    v = np.interp(np.linspace(0, len(v) - 1, n), np.arange(len(v)), v)
                i = c["a"] * 1600 + min(4320, (n - len(v)) // 2)
                samples[i : i + len(v)] = (
                    (np.clip(v, -1, 1) * 32767).round().astype("<i2")[:, None]
                )
                c.update(speech_start_sample=i, speech_samples=len(v))
                break
            if attempt == 2:
                raise ValueError("实际配音过长，无法在保留表演的前提下完整放下")

            def shorten(v, original=text):
                t = v["text"].strip()
                if not 0 < len(t) < len(original):
                    raise ValueError("必须保留语意并缩短")
                return t

            c["text"] = model.ask(
                "shorten",
                "将这一句口语化缩短到给定实长，保留问或答的作用。返回JSON含text。",
                {
                    "role": c["role"],
                    "text": text,
                    "seconds": line["seconds"],
                    "available": span,
                },
                shorten,
            )
    wav = root / "dialogue.wav"
    tmp = wav.with_suffix(".part.wav")
    with wave.open(str(tmp), "wb") as output:
        output.setparams((2, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())
    tmp.replace(wav)
    return str(wav)


def render(root, bank, server, state, patch, sources, voices):
    picture = event(
        root,
        "render_picture",
        patch["cuts"],
        lambda: str(filmstrip(root, patch["cuts"], sources)),
    )
    cues = [dict(c) for c in patch["cues"]]
    # TTS and measured shortening have their own receipts. Copy the edited cues into
    # the render checkpoint so resuming a completed round preserves sample positions.
    wav = speech_mix(root, bank, server, state, cues, voices)
    src = wav or state["film"]
    film = root / "candidate.mp4"

    def mux():
        tmp = root / "candidate.part.mp4"
        media.ff(
            "-i",
            picture,
            "-i",
            src,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac" if wav else "copy",
            *(["-b:a", "160k"] if wav else []),
            "-movflags",
            "+faststart",
            tmp,
        )
        tmp.replace(film)
        media.ff("-xerror", "-i", film, "-f", "null", "-")
        return sha256_file(film)

    sha = event(root, "mux_preview", [sha256_file(picture), sha256_file(src)], mux)
    if sha != sha256_file(film):
        raise ValueError("候选片与渲染回执不符")
    ah = audio_hash(film)
    if wav is None and ah != state["audio_hash"]:
        raise ValueError("固定配音 AAC 指纹变化")
    return {
        "film": str(film),
        "action_limits": state.get("action_limits", {}),
        "sha": sha,
        "audio_hash": ah,
        "cuts": patch["cuts"],
        "cues": cues,
        "wav": wav
        or state.get("wav", str(Path(state["film"]).with_name("dialogue.wav"))),
    }


def changed_intervals(left, right):
    def positions(cuts):
        return [
            (c["shot"], f, tuple(c.get("framing", [0, 0, 100])))
            for c in cuts
            for f in range(c["offset"], c["offset"] + c["frames"])
        ]

    a, b = positions(left["cuts"]), positions(right["cuts"])
    spans = []
    for i, (x, y) in enumerate(zip(a, b, strict=True)):
        if x != y:
            if spans and spans[-1][1] == i:
                spans[-1][1] += 1
            else:
                spans.append([i, i + 1])
    return spans


def compare(root, server, phase, parent, candidate, parent_review, review):
    order = sorted([(parent["sha"], parent_review), (candidate["sha"], review)])
    picture = changed_intervals(parent, candidate)
    sound = []
    if parent["audio_hash"] != candidate["audio_hash"]:
        for old, new in zip(parent["cues"], candidate["cues"], strict=True):
            if any(
                old[k] != new[k]
                for k in (
                    "role",
                    "text",
                    "a",
                    "b",
                    "speech_start_sample",
                    "speech_samples",
                )
            ):
                sound.append([min(old["a"], new["a"]), max(old["b"], new["b"])])
    scope = {"picture": picture, "sound": sound}

    def check(v):
        if (
            v["choice"] not in ("A", "B", "tie")
            or not v["reason"]
            or not isinstance(v.get("lost_context_in"), list)
            or any(x not in ("A", "B") for x in v["lost_context_in"])
        ):
            raise ValueError(
                "用版本名A/B填写lost_context_in；两版都保住人物、地点和共同任务则填空数组"
            )
        if v["choice"] != "tie":
            point = v.get("evidence_frame")
            spans = scope.get(v.get("evidence_channel"), [])
            if type(point) is not int or not any(a <= point < b for a, b in spans):
                raise ValueError("首选须引用实改的声或画区间内的一帧；缺证判tie")
        return v

    priority = (
        "同一音轨试剪，优先看静音是否更能读出双方与前因后果，以及带声画面是否更贴交接。"
        if phase == "picture"
        else "优先看有声问答是否真实接上，说者、听者或有意的沉默清楚，兼顾静音变化与交易空间。"
    )
    v = Decisions(root, server).ask(
        "compare",
        priority
        + "两个匿名版本都是独立实片的盲看记录。按具体时间和动作比较，分数只是线索。无可辨改善给tie。lost_context_in是失去身份、场地或共同任务的版本名数组；保持原信息的版不要列入。每秒30帧。只有差异区间能作偏好依据；相同段落或相同音轨的描述出入是审片误差。返回JSON含choice、reason、lost_context_in，非平局须另含evidence_channel（picture或sound）及evidence_frame（变化区间内整数帧）。",
        {"A": order[0][1], "B": order[1][1], "changed_intervals_frames": scope},
        check,
    )
    winner = None if v["choice"] == "tie" else order[("A", "B").index(v["choice"])][0]
    return {
        **v,
        "order": [x[0] for x in order],
        "regression": v["choice"] in v["lost_context_in"],
        "adopt": winner == candidate["sha"] and v["choice"] not in v["lost_context_in"],
    }


def measure(folder):
    totals = {
        "input": 0,
        "output": 0,
        "cached_input": 0,
        "text_requests": 0,
        "video_requests": 0,
        "audio_input": 0,
        "video_input": 0,
        "tts_new": 0,
        "tts_cached": 0,
        "unmetered_requests": 0,
    }
    records = []
    for f in folder.glob("decisions/*/submitted-*.json"):
        totals["text_requests"] += 1
        reply = f.with_name(f.name.replace("submitted-", "provider-"))
        records.append(read(reply)["response"] if reply.exists() else {})
    for f in folder.glob("views/*/request-*.json"):
        totals["video_requests"] += 1
        reply = f.with_name(f.name.replace("request-", "response-"))
        records.append(read(reply)["body"] if reply.exists() else {})
    for reply in records:
        u = reply.get("usage")
        if not u:
            totals["unmetered_requests"] += 1
            continue
        totals["input"] += u["prompt_tokens"]
        totals["output"] += u["completion_tokens"]
        detail = u.get("prompt_tokens_details") or {}
        for k, provider in [
            ("cached_input", "cached_tokens"),
            ("audio_input", "audio_tokens"),
            ("video_input", "video_tokens"),
        ]:
            totals[k] += detail.get(provider, 0) or 0
    calls = {}
    for f in folder.glob("tools/*.json"):
        row = read(f)
        calls[row["name"]] = calls.get(row["name"], 0) + 1
        if row["name"] == "get_utterance" and row["status"] == "done":
            totals["tts_cached" if row["result"]["cached"] else "tts_new"] += 1
    return {**totals, "tools": calls, "tool_total": sum(calls.values())}


def run(args):
    parent = args.parent.resolve()
    initial, sources, evidence, cast, voices, manifest = load_parent(parent)
    server = Path(args.server or manifest["server"])
    os.environ.setdefault(
        "DASHSCOPE_API_KEY",
        read(server.with_name("credentials.json"))["DASHSCOPE_API_KEY"],
    )
    limits = {k: v["frames"] for k, v in evidence.items()}
    with Session(args.run) as s, s.lock("edit-loop"):
        root = s.root
        signature = digest(
            [
                initial["sha"],
                initial["cuts"],
                initial["cues"],
                evidence,
                voices,
                cast,
                args.rounds,
                str(server),
            ]
        )
        if s.get("loop_input") not in (None, signature):
            raise ValueError("输入或预算改变，须另建会话")
        action_signature = digest(initial["action_limits"])
        if s.get("action_limits") not in (None, action_signature):
            raise ValueError("父片动作区间改变，须另建会话")
        with s.db:
            s.put("loop_input", signature)
            s.put("action_limits", action_signature)
        last = root / "result.json"
        if last.exists() and read(last).get("policy") == "joint-edit-v2":
            result = read(last)
            for item in [result["baseline"], *result["winners"].values()]:
                if sha256_file(item["film"]) != item["sha"]:
                    raise ValueError("已完成版本文件不匹配")
            return result
        b = root / "baseline"
        b.mkdir(exist_ok=True)
        event(b, "read_frozen_pool", [signature], lambda: limits)
        observed = blind(b, initial)
        baseline_review = observed
        current = initial
        history = []
        winners = {}
        bank = root / "voice-bank"
        bank.mkdir(exist_ok=True)
        for phase in ("picture", "dialogue"):
            previous = None
            entry = current
            for n in range(1, args.rounds + 1):
                stage = f"{phase}-{n}"
                folder = root / stage
                folder.mkdir(exist_ok=True)
                done = folder / "round.json"
                if done.exists():
                    row = read(done)
                    if (
                        row["parent"] != current["sha"]
                        or sha256_file(row["candidate"]["film"])
                        != row["candidate"]["sha"]
                    ):
                        raise ValueError("轮次父版本或候选文件与回执不符")
                else:
                    patch = decide(
                        folder,
                        server,
                        phase,
                        current,
                        observed,
                        evidence,
                        cast,
                        previous,
                    )
                    checkpoint = folder / "render.json"
                    if checkpoint.exists() and read(checkpoint)["key"] == digest(
                        [current["sha"], patch]
                    ):
                        candidate = read(checkpoint)["candidate"]
                        if sha256_file(candidate["film"]) != candidate["sha"]:
                            raise ValueError("渲染回执不符")
                    else:
                        candidate = render(
                            folder, bank, server, current, patch, sources, voices
                        )
                        write_json(
                            checkpoint,
                            {
                                "key": digest([current["sha"], patch]),
                                "candidate": candidate,
                            },
                        )
                    verdict = blind(folder, candidate)
                    decision = compare(
                        folder, server, phase, current, candidate, observed, verdict
                    )
                    row = {
                        "stage": stage,
                        "parent": current["sha"],
                        "plan": patch["plan"],
                        "candidate": candidate,
                        "review": verdict,
                        "decision": decision,
                        "metrics": measure(folder),
                    }
                    write_json(done, row)
                history.append(row)
                print(stage, "adopt", row["decision"]["adopt"], flush=True)
                if row["decision"]["adopt"]:
                    current, observed = row["candidate"], row["review"]
                previous = {
                    "last_plan": row["plan"],
                    "adopted": row["decision"]["adopt"],
                    "reason": row["decision"]["reason"],
                }
                exercised = phase == "picture" or (
                    current["cuts"] != entry["cuts"]
                    and current["audio_hash"] != entry["audio_hash"]
                )
                if phase == "dialogue" and current["cuts"] == entry["cuts"]:
                    previous["pending_edit"] = (
                        "已看过实际带声版，下一轮需要试一处真实的画面剪点，让回应或听者的反应落在相应语音上。保住已经清楚的答话。"
                    )
                if (
                    exercised
                    and row["decision"]["adopt"]
                    and all(
                        observed["sound"]["scores"][k] == 2 for k in ("handoff", "fit")
                    )
                    and observed["mute"]["scores"]["turn"] == 2
                ):
                    break
            winners[phase] = current
        result = {
            "policy": "joint-edit-v2",
            "baseline": initial,
            "baseline_review": baseline_review,
            "baseline_metrics": measure(b),
            "frozen_sources": limits,
            "rounds": history,
            "winners": winners,
        }
        write_json(last, result)
        return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--parent", required=True, type=Path)
    p.add_argument("--run", required=True, type=Path)
    p.add_argument("--server", type=Path)
    p.add_argument("--rounds", type=int, default=2, choices=range(1, 5))
    p.add_argument(
        "--follow-reference",
        action="store_true",
        help="锁参考原句和角色，按实长重剪画面",
    )
    p.add_argument("--dialogue-sheet", type=Path, help="可选的已校对原句和配词表")
    p.add_argument("--through", help="保留至哪句参考原话")
    p.add_argument("--intent", help="要保住的段落和允许的轻微改动")
    p.add_argument("--turn-inputs", type=Path, help="固定配音逐句复看与局部返修所用的素材、原剪辑和录音清单；--parent 指向 case.json 所在目录")
    p.add_argument("--cache", type=Path, help="可复用的源帧缓存目录")
    args = p.parse_args()
    if args.turn_inputs:
        from .dialogue_turn_loop import run as run_turns
        if not args.server:
            p.error("--turn-inputs requires --server")
        if args.follow_reference or args.dialogue_sheet or args.through:
            p.error("选择固定配音返修或参考剧本改编的一种模式")
        args.case_dir, args.output = args.parent, args.run
        args.cache = args.cache or args.run / "source-cache"
        return run_turns(args)
    if args.follow_reference or args.dialogue_sheet or args.through:
        from .reference_scene import run as run_passage

        if not args.intent:
            p.error("按参考剪辑须给出 --intent")
        run_passage(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
