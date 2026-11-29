"""Cut an ordered passage from the actual reference dialogue against a selected scene."""

import argparse
import json
import math
import os
import sqlite3
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from difflib import SequenceMatcher
from pathlib import Path

from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from . import media
from .edit_loop import check_action_replay, load_parent, measure, utterance
from .recorded_edit import Decisions, read
from .session import Session, digest
from .visual_story import filmstrip


def plain(text):
    return "".join(c for c in text if c.isalnum())


def source_dialogue(parent):
    uri = (parent / "session.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute(
            "SELECT value FROM state WHERE name=?", ("reference",)
        ).fetchone()
    if not row:
        raise ValueError("缺少原参考逐句转写")
    return json.loads(row[0])["transcript"]


def checked_passage(plan, transcript, cast, *, whole=False):
    turns = plan["turns"]
    if not turns or not plan.get("ending") or not plan.get("omitted"):
        raise ValueError("选定连续段落、完整收句和省略理由")
    cursor = turns[0]["first"]
    if type(cursor) is not int or not 1 <= cursor <= len(transcript):
        raise ValueError("原句编号从1开始")
    result = []
    for t in turns:
        a, b = t["first"], t["last"]
        if (
            type(a) is not int
            or type(b) is not int
            or a != cursor
            or not a <= b <= len(transcript)
            or t["role"] not in cast
        ):
            raise ValueError(
                "同一人一次发言可合并相邻原句，所取段落不得漏句、换序或重用"
            )
        rows = transcript[a - 1 : b]
        source = "".join(x["text"] for x in rows)
        adapted = plain(source)
        for item in t.get("replace", []):
            old, new = plain(item["old"]), plain(item["new"])
            if not old or not new or old not in adapted or not item.get("why"):
                raise ValueError(f"第{a}组中找不到修改的原词或替换缺理由：{source}")
            adapted = adapted.replace(old, new)
        if adapted != plain(t["text"]):
            raise ValueError(f"第{a}组配音超出逐词替换表，按替换表须为：{adapted}")
        result.append(
            {
                **t,
                "source_text": source,
                "source_start": rows[0]["start"],
                "source_end": rows[-1]["end"],
            }
        )
        cursor = b + 1
    if whole and (turns[0]["first"] != 1 or cursor != len(transcript) + 1):
        raise ValueError("选定的原文范围必须从首句完整演到末句")
    src = "".join(plain(t["source_text"]) for t in result)
    out = "".join(plain(t["text"]) for t in result)
    kept = sum(
        x.size
        for x in SequenceMatcher(None, src, out, autojunk=False).get_matching_blocks()
    )
    if kept / max(len(src), len(out)) < 0.70:
        raise ValueError(
            "连续原段落的措辞变动过大；只替换必要物件、量词或经核实的听写错字"
        )
    return {
        **plan,
        "turns": result,
        "matched_chars": kept,
        "source_chars": len(src),
        "adapted_chars": len(out),
    }


def use_dialogue_sheet(sheet, transcript, cast, reference_sha, through):
    if sheet["reference_sha256"] != reference_sha:
        raise ValueError("逐句校对表的参考视频指纹不符")
    rows = sheet["rows"]
    updated = [dict(r) for r in transcript]
    if not rows or not sheet.get("ending") or not sheet.get("omitted"):
        raise ValueError("缺少校对原句或选段结尾")
    turns = []
    for idx, row in enumerate(rows):
        i = row["id"]
        if (
            type(i) is not int
            or not 1 <= i <= len(transcript)
            or (idx and i != rows[idx - 1]["id"] + 1)
        ):
            raise ValueError("校对表必须使用原参考连续且不重复的原句编号")
        if (
            row["role"] not in cast
            or not plain(row["text"])
            or not plain(row["source_text"])
        ):
            raise ValueError("每句均须有原话、配词以及已选场景中的说者")
        src = updated[i - 1]
        src.update(
            text=row["source_text"],
            start=row.get("start", src["start"]),
            end=row.get("end", src["end"]),
        )
        if (
            not 0 <= src["start"] < src["end"]
            or (i > 1 and src["start"] < updated[i - 2]["end"])
            or (i < len(transcript) and src["end"] > transcript[i]["start"])
        ):
            raise ValueError("校对的语音边界超出相邻原句")
        if turns and turns[-1]["role"] == row["role"]:
            turns[-1]["last"] = i
            turns[-1]["text"] += row["text"]
        else:
            turns.append(
                {"first": i, "last": i, "role": row["role"], "text": row["text"]}
            )
    if through and plain(through) != plain(transcript[rows[-1]["id"] - 1]["text"]):
        raise ValueError("校对表结尾与指定收句不符")
    for t in turns:
        group = updated[t["first"] - 1 : t["last"]]
        t.update(
            source_text="".join(c["text"] for c in group),
            source_start=group[0]["start"],
            source_end=group[-1]["end"],
        )
    src = "".join(plain(r["source_text"]) for r in rows)
    out = "".join(plain(r["text"]) for r in rows)
    kept = sum(
        m.size
        for m in SequenceMatcher(None, src, out, autojunk=False).get_matching_blocks()
    )
    return {
        **sheet,
        "turns": turns,
        "matched_chars": kept,
        "source_chars": len(src),
        "adapted_chars": len(out),
        "mode": "checked-dialogue",
    }, updated


def prepare(parent, session, intent, through=None, sheet=None, server_override=None):
    initial, sources, evidence, cast, voices, manifest = load_parent(parent)
    reference = Path(manifest["reference"])
    if sha256_file(reference) != manifest["reference_sha256"]:
        raise ValueError("参考视频指纹与原会话不符")
    transcript = source_dialogue(parent)
    original = transcript
    if through:
        hits = [
            i for i, r in enumerate(transcript) if plain(r["text"]) == plain(through)
        ]
        if len(hits) != 1:
            raise ValueError("收尾原句必须唯一匹配参考转写")
        transcript = transcript[: hits[0] + 1]
    key = digest(
        [
            sheet,
            through,
            initial["sha"],
            manifest["reference_sha256"],
            transcript,
            evidence,
            cast,
            voices,
            intent,
        ]
    )
    if session.get("source_passage") not in (None, key):
        raise ValueError("参考或委托变更，请另开运行目录")
    with session.db:
        session.put("source_passage", key)
    root = session.root
    server = Path(server_override or manifest["server"])
    os.environ.setdefault(
        "DASHSCOPE_API_KEY",
        read(server.with_name("credentials.json"))["DASHSCOPE_API_KEY"],
    )
    model = Decisions(root, server)
    catalogue = {k: [v["frames"], v["action"]] for k, v in evidence.items()}
    if sheet:
        plan, original = use_dialogue_sheet(
            sheet, original, cast, manifest["reference_sha256"], through
        )
    else:
        plan = model.ask(
            "select-reference-passage",
            "根据用户委托挑参考里可以拍的一段连续对手戏，保留原话、原序、报价、反问、重复施压及完整收句。优先从第一场第一句到完整交锋的最后一句，遇到下一段须有特定证物、动作或换场就收。"
            "每个turn是同一个角色连着说的一口气，可以合并相邻ASR句。不要交换原片角色，不能增加支线。道具不同时只改必要的货名、量词、质保用词及相关动词；价钱、双关句式和回应原样保留。"
            "每组给first,last（从1开始的原句编号），role，text（可加入中文标点），replace（按顺序替换原文子串的数组，各项old/new/why，完全不改填空数组）。"
            "程序按顺序对原文执行str.replace，忽略标点后结果必须等于text。避免笼统整句改写。返回含turns、ending、omitted的JSON。",
            {
                "intent": intent,
                "speakers": cast,
                "visible_material": catalogue,
                "retained_last_quote": through,
                "subsequent_material_out_of_scope": [
                    r["text"] for r in original[len(transcript) : len(transcript) + 2]
                ],
                "transcript": [
                    [i, round(r["start"], 2), r["text"]]
                    for i, r in enumerate(transcript, 1)
                ],
            },
            lambda v: checked_passage(v, transcript, cast, whole=bool(through)),
            budget=7500,
        )
    write_json(root / "passage.json", plan)
    return (
        initial,
        sources,
        evidence,
        cast,
        voices,
        model,
        server,
        reference,
        original,
        plan,
    )


def prepare_audio(root, plan, transcript, reference, voices):
    turns = plan["turns"]

    def get_line(t):
        return utterance(root, voices[t["role"]], t["role"], t["text"])

    # Identical lines share one speech file and one request even within a batch.
    unique = {(t["role"], t["text"]): t for t in turns}
    with ThreadPoolExecutor(2) as pool:
        speech = dict(zip(unique, pool.map(get_line, unique.values()), strict=True))
    tracks = {"adapted": bytearray(), "reference": bytearray()}
    clock = []
    for i, t in enumerate(turns):
        a, b = t["source_start"], t["source_end"]
        left = max(0, a - 0.20)
        right = b + 0.20
        if t["first"] > 1:
            left = max(left, (transcript[t["first"] - 2]["end"] + a) / 2)
        if t["last"] < len(transcript):
            right = min(right, (b + transcript[t["last"]]["start"]) / 2)
        spec = speech[t["role"], t["text"]]
        dest = ["-map", "0:a:0", "-ac", 2, "-ar", 48000, "-f", "s16le", "-"]
        original = media.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                left,
                "-i",
                reference,
                "-t",
                right - left,
                *dest,
            ]
        )
        dub = media.run(["ffmpeg", "-v", "error", "-i", spec["path"], *dest])
        if not original or not dub:
            raise ValueError("实际语音为空")
        lead = round(48000 * (0.50 if i == 0 else 0.06))
        tail = round(48000 * (0.35 if i + 1 == len(turns) else 0.08))
        n = math.ceil((lead + max(len(original), len(dub)) // 4 + tail) / 1600)
        start = len(tracks["adapted"]) // 6400
        for k, pcm in [("reference", original), ("adapted", dub)]:
            tracks[k].extend(
                bytes(lead * 4) + pcm + bytes(n * 6400 - lead * 4 - len(pcm))
            )
        clock.append(
            {
                **t,
                "id": i + 1,
                "start_frame": start,
                "frames": n,
                "end_frame": start + n,
                "original_audio_start": left,
                "original_audio_end": right,
                "speech_start_sample": start * 1600 + lead,
                "speech_samples": len(dub) // 4,
                "ref_samples": len(original) // 4,
                "voice": voices[t["role"]],
            }
        )
    for k, pcm in tracks.items():
        path = root / (k + ".wav")
        with wave.open(str(path.with_suffix(".part.wav")), "wb") as output:
            output.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            output.writeframes(pcm)
        path.with_suffix(".part.wav").replace(path)
    write_json(root / "clock.json", clock)
    return clock


def checked_picture(raw, clock, evidence, action_limits):
    from .redub import checked_framing

    rows = raw["turns"]
    if len(rows) != len(clock):
        raise ValueError(f"依次给全部{len(clock)}次发言安排镜头")
    out = []
    for cue, row in zip(clock, rows, strict=True):
        if row["id"] != cue["id"] or not row.get("why"):
            raise ValueError("每组须用对应的发言号和画面理由")
        takes = row["use"]
        if not takes:
            raise ValueError(f"第{cue['id']}次缺画面")
        capacities = []
        for take in takes:
            k = take["shot"]
            a = take["offset"]
            if (
                k not in evidence
                or type(a) is not int
                or not 0 <= a < evidence[k]["frames"]
            ):
                raise ValueError(f"第{cue['id']}组有未看过的镜头或源入点越界")
            cap = take.get("available", evidence[k]["frames"] - a)
            if type(cap) is not int or not 1 <= cap <= evidence[k]["frames"] - a:
                raise ValueError(f"{k} 从{a}起最多可用{evidence[k]['frames'] - a}帧")
            if take.get("framing"):
                checked_framing(take["framing"])
            capacities.append(cap)
        remaining = cue["frames"]
        if sum(capacities) < remaining or len(takes) > remaining:
            raise ValueError(
                f"第{cue['id']}组实际要{remaining}帧，候选总共只有{sum(capacities)}帧；补能连续承接的镜或挪源入点"
            )
        for j, (take, cap) in enumerate(zip(takes, capacities, strict=True)):
            # Divide the slot among the proposed source windows, honoring each trim and its capacity.
            n = min(
                cap,
                max(
                    1,
                    remaining - sum(capacities[j + 1 :]),
                    round(remaining * cap / sum(capacities[j:])),
                ),
            )
            n = min(n, remaining - (len(takes) - j - 1))
            cut = {"shot": take["shot"], "offset": take["offset"], "frames": n}
            if take.get("framing"):
                cut["framing"] = take["framing"]
            out.append(cut)
            remaining -= n
        if remaining:
            raise ValueError("发言时钟与剪点不一致")
    check_action_replay(out, action_limits)
    return {"cuts": out, "decisions": rows}


def choose_legal_windows(model, group, evidence, cast, action_limits, prefix):
    from .dialogue_edit import free_windows

    windows = {}
    for shot, record in evidence.items():
        source, start = action_limits["origins"][shot]
        reserved = [(a, b) for sha, a, b in action_limits["protected"] if sha == source]
        for left, right in free_windows(start, start + record["frames"], reserved):
            if right - left < 6:
                continue
            key = f"{shot}@{left - start}"
            windows[key] = {
                "shot": shot,
                "offset": left - start,
                "available": right - left,
            }

    def validate(v):
        rows = []
        if [r["id"] for r in v["turns"]] != [r["id"] for r in group]:
            raise ValueError("按原组全部发言选择")
        for row, cue in zip(v["turns"], group, strict=True):
            keys = row["windows"]
            if (
                not keys
                or any(k not in windows for k in keys)
                or len(set(keys)) != len(keys)
            ):
                raise ValueError("每个发言给出几个不同的真实窗口编号，按优先级排序")
            use = []
            for k in keys:
                use.append(windows[k])
                if sum(t["available"] for t in use) >= cue["frames"]:
                    break
            if sum(t["available"] for t in use) < cue["frames"]:
                raise ValueError(f"发言 {cue['id']} 备选总长不足，请多给一个同角色窗口")
            rows.append({"id": cue["id"], "why": row["why"], "use": use})
        return rows

    return model.ask(
        "rank-usable-dialogue-windows",
        "为每次锁定对白从给出的可用镜头窗口选画面。每句按优先级给3至5个不同窗口，程序按发言时长从前往后取足。稳定的两人对谈可复用；不要把无关角色放进这场。"
        "从对戏、说者、听者表情出发。返回turns，每项id、windows（按优先级排序的窗口编号字符串）、why（一句简短画面理由）。",
        {
            "cast": cast,
            "turns": [[c["id"], c["role"], c["text"], c["frames"]] for c in group],
            "windows": {
                k: [t["available"], evidence[t["shot"]]["action"]]
                for k, t in windows.items()
            },
            "previous": [[r["id"], [x["shot"] for x in r["use"]]] for r in prefix],
        },
        validate,
        budget=1800,
    )


def choose_picture(root, model, clock, evidence, cast, action_limits, prior=None):
    windows = {k: [v["frames"], v["action"]] for k, v in evidence.items()}
    views = {v["receipt"]: v["observation"] for v in evidence.values()}
    task = (
        "逐次发言按原剧本剪画面。台词、说者、出场顺序和已定录音不可改。"
        "使用同一组当事人与场地。先让人看清谁在做生意、面向谁，再按问答换人的时机选说者、听者、货品或双方同框。"
        "重要的追问和摊牌每次要看清受话者的反应，别让开心的特写替人发火；嘴部看不清就让听者或同框接话。"
        "稳定的回应镜允许复用，同一显著动作不重播；排除后来的无关演员。检查源窗口内的变镜和中途入画。"
        "返回turns数组，每项id、why、use。use为有序取景数组，每项shot、offset（当地源入帧）、available（从此开始可用的帧数，可省略以用到结尾）。"
        "每组可用帧数之和至少覆盖录音所需帧数；程序按所给各段可用长度比例裁至录音实长，不循环拉长。可用framing字段[左%,上%,画幅占比%]让说者更醒目，保证双方面孔、嘴或关键货品留在画面。"
        "如有上一版的实片观察，只提交需要修的发言号，其余完整保留。"
    )
    prevrows = {r["id"]: r for r in prior["decisions"]} if prior else {}

    def validate(v):
        if prior:
            changes = v["turns"]
            if len({r["id"] for r in changes}) != len(changes) or any(
                r["id"] not in prevrows for r in changes
            ):
                raise ValueError("只修改已有发言号")
            merged = {**prevrows, **{r["id"]: r for r in changes}}
            v = {"turns": [merged[c["id"]] for c in clock]}
        return checked_picture(v, clock, evidence, action_limits)

    inputs = {
        "cast": cast,
        "frozen_turns": [[c["id"], c["role"], c["text"], c["frames"]] for c in clock],
        "source_windows": windows,
        "source_observations": list(views.values()),
        "prior": prior,
        "single_use_in_shot": {
            k: [
                [max(0, a - start), min(windows[k][0], b - start)]
                for sha, a, b in action_limits["protected"]
                if sha == src and a < start + windows[k][0] and b > start
            ]
            for k, (src, start) in action_limits["origins"].items()
        },
    }
    if prior or len(clock) <= 4:
        return model.ask(
            "repair-reference-picture" if prior else "cut-reference-picture",
            task,
            inputs,
            validate,
            budget=3600,
        )

    # A few adjacent turns fit in one decision. The next group inherits the real
    # selections so it can keep the actors in place and avoid replaying an action.
    rows = []
    for start in range(0, len(clock), 4):
        group = clock[start : start + 4]
        prefix = list(rows)

        def verify_group(v, group=group, prefix=prefix):
            if [r["id"] for r in v["turns"]] != [c["id"] for c in group]:
                raise ValueError("只按顺序提交本组需要的发言号")
            combined = prefix + v["turns"]
            checked_picture(
                {"turns": combined}, clock[: len(combined)], evidence, action_limits
            )
            return v["turns"]

        block_input = {
            **inputs,
            "frozen_turns": inputs["frozen_turns"][start : start + 4],
            "previous_cuts": prefix,
        }
        try:
            batch = model.ask(
                "cut-reference-group",
                task + "本次只剪列出的这组。每个理由用一句短语。",
                block_input,
                verify_group,
                budget=3000,
            )
        except ValueError:
            # A syntactically valid proposal may still replay an action or run over a source.
            # Offer ranked, pre-trimmed windows and verify the combined physical timeline again.
            batch = choose_legal_windows(
                model, group, evidence, cast, action_limits, prefix
            )
            verify_group({"turns": batch})
        rows.extend(batch)
    return checked_picture({"turns": rows}, clock, evidence, action_limits)


def mux(root, picture, audio, name):
    film = root / (name + ".mp4")
    tmp = film.with_suffix(".part.mp4")
    media.ff(
        "-i",
        picture,
        "-i",
        audio,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        tmp,
    )
    tmp.replace(film)
    return film


def run(args):
    from .edit_loop import audio_hash, blind, compare

    parent = args.parent.resolve()
    with Session(args.run) as session, session.lock("passage"):
        root = session.root
        (
            initial,
            sources,
            evidence,
            cast,
            voices,
            model,
            server,
            ref,
            transcript,
            plan,
        ) = prepare(
            parent,
            session,
            args.intent,
            args.through,
            read(args.dialogue_sheet) if args.dialogue_sheet else None,
            getattr(args, "server", None),
        )
        rounds = getattr(args, "rounds", 2)
        settings = digest([str(server), rounds])
        if session.get("passage_settings") not in (None, settings):
            raise ValueError("运行配置改变，请另开运行目录")
        with session.db:
            session.put("passage_settings", settings)
        last = root / "reference-cut.json"
        if last.is_file():
            result = read(last)
            if all(
                sha256_file(result[k]["film"]) == result[k]["sha"]
                for k in ("adapted", "reference")
            ):
                return result
            raise ValueError("交付文件指纹已改变")
        clock = prepare_audio(root, plan, transcript, ref, voices)
        prior = winner = winning_review = selected_picture = None
        history = []
        for idx in range(1, rounds + 1):
            folder = root / f"picture-{idx}"
            folder.mkdir(exist_ok=True)
            edit = choose_picture(
                root, model, clock, evidence, cast, initial["action_limits"], prior
            )
            if prior and edit["cuts"] == winner["cuts"]:
                break
            picture = filmstrip(folder, edit["cuts"], sources)
            film = mux(folder, picture, root / "adapted.wav", "adapted")
            state = {
                "film": str(film),
                "sha": sha256_file(film),
                "audio_hash": audio_hash(film),
                "cuts": edit["cuts"],
                "cues": [
                    {**c, "a": c["start_frame"], "b": c["end_frame"]} for c in clock
                ],
            }
            review = blind(folder, state)
            decision = (
                compare(
                    folder, server, "picture", winner, state, winning_review, review
                )
                if prior
                else {"adopt": True}
            )
            history.append(
                {
                    "edit": edit,
                    "review": review,
                    "decision": decision,
                    "sha": state["sha"],
                }
            )
            if decision["adopt"]:
                winner, winning_review, selected_picture = state, review, picture
                prior = {"decisions": edit["decisions"], "actual_review": review}
            else:
                # Further attempts must use the accepted parent and its actual review.
                prior = {**prior, "rejected": decision["reason"]}
        literal = mux(root, selected_picture, root / "reference.wav", "reference")
        result = {
            "reference_sha": sha256_file(ref),
            "parent_sha": initial["sha"],
            "plan": plan,
            "clock": clock,
            "adapted": winner,
            "reference": {"film": str(literal), "sha": sha256_file(literal)},
            "history": history,
            "usage": {
                d.name: measure(d) for d in [root, *sorted(root.glob("picture-[0-9]"))]
            },
        }
        write_json(last, result)
        return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--parent", type=Path, required=True)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--intent", required=True)
    p.add_argument("--rounds", type=int, default=2, choices=range(1, 5))
    p.add_argument("--server", type=Path)
    p.add_argument(
        "--dialogue-sheet",
        type=Path,
        help="与参考 SHA 绑定、逐句核过说者和配词的 JSON，可选",
    )
    p.add_argument("--through", help="只可引用已转写的一句来锁定段落结尾")
    run(p.parse_args())


if __name__ == "__main__":
    main()
