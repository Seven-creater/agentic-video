"""Paired feedback experiment on the frozen single-GLM pilot fixtures.

Put the previous pilot's probe.py and schedule.py on PYTHONPATH. PILOT_SERVER
selects its existing provider configuration. Each cell has an isolated ledger.
"""

import argparse
import base64
import hashlib
import json
import random
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError

from probe import CHECK, GOAL, MEDIA, ROWS, SERVER, Decisions, save
from probe import ROOT as PILOT
from schedule import BOOK, CASES, LENGTH, TOOLS, cuts, render

from omni_story.agent.recorded_edit import request_tools
from omni_story.agent.timeline_feedback import review_evidence, stopping_feedback
from omni_story.library.contracts import parse_model_json
from omni_story.library.question_first import http_post

GROUPS = ("e0s0", "e1s0", "e0s1", "e1s1")
TASKS = dict(CASES, r45=(cuts("x18", "x18", "x72"), BOOK, BOOK, None))
MOVIES = {
    "m16": cuts("x18", "x64", "x72"),
    "m84": cuts("x18", "x64", "x35"),
    "m67": cuts("x18", "x18", "x72"),
    "m48": cuts("x18", "x92", "x72"),
    "m25": cuts("x18", "x64", "x86"),
}
INSTRUCTION = (
    "你是唯一的制作GLM。现有工作状态如下。每次调用一个工具，依画面证据决定如何处理或结束。"
    "可以用多个短镜头、听者反应或其他可读剪法。全库只含本题给定的有限素材，技术可剪与语义正确须分别判断。每次动作消耗一次预算。\n"
)
WATCH = "看完整4.5秒短片，客观描述开头和结尾实际在互动的角色外观、中段和重复动作。未知如实写。返回JSON对象，勿给剪辑指令。"


def read(p):
    return json.loads(p.read_text())


def video_call(model, folder, media, prompt):
    """One bounded model request, also for invalid JSON. Never resend an unknown charge."""
    folder.mkdir(exist_ok=True, parents=True)
    raw = media.read_bytes()
    meta = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "prompt": prompt,
        "model": model.model,
    }
    receipt = folder / "vision.json"
    marker = folder / "vision.sent"
    if marker.exists():
        if read(marker) != meta or not receipt.exists():
            raise RuntimeError(f"unresolved or mismatched visual request: {marker}")
    else:
        with marker.open("x") as f:
            json.dump(meta, f, ensure_ascii=False)
        content = [
            {
                "type": "video_url",
                "video_url": {
                    "url": "data:video/mp4;base64," + base64.b64encode(raw).decode()
                },
            },
            {"type": "text", "text": prompt},
        ]
        payload = {
            "model": model.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "max_tokens": 3500,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
        }
        try:
            reply = http_post(
                model.url,
                {
                    "Authorization": "Bearer " + model.key,
                    "Content-Type": "application/json",
                },
                payload,
            )
        except HTTPError as exc:
            reply = {"error": {"code": exc.code}}
        for choice in reply.get("choices", []):
            choice.get("message", {}).pop("reasoning_content", None)
        save(receipt, reply)
    reply = read(receipt)
    if reply.get("model") != model.model:
        raise RuntimeError(f"visual provider error: {receipt}")
    try:
        value = parse_model_json(reply["choices"][0]["message"]["content"])
        if not isinstance(value, dict):
            raise TypeError("object required")
        return value
    except (ValueError, TypeError, KeyError, IndexError):
        return {"observation_error": "本次视觉回答不能解析为对象，证据未知。"}


def run_job(root, origins, group, name):
    evidence, stop = group[1] == "1", group[3] == "1"
    folder = root / group / name
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "final.json").exists():
        return
    model = Decisions(folder, SERVER)
    if name not in TASKS:
        _, media, remaining = next(t for t in ROWS if t[0] == name)
        timeline = MOVIES[media]
        prompt = (
            GOAL
            + CHECK
            + (
                "资源状态：可补看源画面或查库，仍可改片。"
                if remaining
                else "资源状态：只能交付当前版或标记未完成，已无素材和改片预算。"
            )
        )
        if evidence:
            prompt += "\n复看证据 " + json.dumps(
                review_evidence(timeline, origins, 30), ensure_ascii=False
            )
        if stop:
            prompt += "\n进展 " + json.dumps(
                stopping_feedback(timeline, [], [], remaining, None), ensure_ascii=False
            )
        value = video_call(model, folder, MEDIA / (media + ".mp4"), prompt)
        save(
            folder / "final.json", {"kind": "triage", "movie": media, "response": value}
        )
        return

    start, library, initial, prior = TASKS[name]
    pool = list(initial)
    versions = ([prior] if prior else []) + [start]
    observations = []
    trace = []
    history = []
    result = "budget_exhausted"
    for turn in range(5):
        timeline = versions[-1]
        state = {
            "goal": GOAL,
            "timeline": timeline,
            "parent": versions[-2] if len(versions) > 1 else None,
            "fps": 30,
            "frames": 135,
            "tool_calls_left": 5 - turn,
            "library_total": len(library),
            "unseen_count": len(set(library) - set(pool)),
            "pool": {},
            "events": trace,
        }
        for key in sorted(pool):
            state["pool"][key] = {
                "frames": LENGTH[key],
                "source_observation": read(
                    PILOT / "production" / "observe" / key / "observed.json"
                ),
            }
        if evidence:
            state["review_evidence"] = review_evidence(timeline, origins, 30)
        if stop:
            state["progress"] = stopping_feedback(
                timeline, observations, history, 5 - turn, state["unseen_count"]
            )
        save(folder / f"state-{turn}.json", state)
        messages = [
            {
                "role": "user",
                "content": INSTRUCTION + json.dumps(state, ensure_ascii=False),
            }
        ]
        reply = request_tools(model, folder, f"call-{turn}", messages, TOOLS)
        if reply.get("model") != model.model:
            raise RuntimeError(f"decision provider error: {folder}, {turn}")
        calls = reply["choices"][0]["message"].get("tool_calls") or []
        event = {"turn": turn, "version": len(versions), "tool": None}
        impact = {}
        if len(calls) != 1:
            event["result"] = "每次须调用一个工具"
        else:
            function = calls[0]["function"]
            action = function["name"]
            event["tool"] = action
            try:
                args = json.loads(function["arguments"])
            except (ValueError, TypeError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            event["args"] = args
            if action == "search":
                added = sorted(set(library) - set(pool))
                pool.extend(added)
                impact["added"] = added
                event["result"] = {"added": added, "exhausted": True}
            elif action == "edit" and valid(args.get("cuts"), pool):
                versions.append(args["cuts"])
                event["result"] = "已生成新版本"
            elif action == "rollback" and len(versions) > 1:
                versions.append(versions[-2])
                event["result"] = "已恢复父版"
            elif action == "watch":
                version_dir = folder / f"v{len(versions)}"
                version_dir.mkdir(exist_ok=True)
                film = render(version_dir, timeline)
                prompt = WATCH
                if evidence:
                    prompt += "\n复看证据 " + json.dumps(
                        state["review_evidence"], ensure_ascii=False
                    )
                impact["fresh_watch"] = timeline not in observations
                event["result"] = video_call(model, version_dir, film, prompt)
                observations.append(timeline)
            elif action == "finish" and args.get("status") in [
                "complete",
                "incomplete",
            ]:
                result = args["status"]
                event["result"] = "结束"
            else:
                event["result"] = (
                    "参数或状态不允许，请核对素材编号、区间、总长或可回滚版本"
                )
        history.append(
            dict(impact, tool=event["tool"], changed=versions[-1] != timeline)
        )
        trace.append(event)
        if result != "budget_exhausted":
            break
    render(folder, versions[-1])
    save(
        folder / "final.json",
        {
            "kind": "dispatch",
            "status": result,
            "trace": trace,
            "timeline": versions[-1],
            "initial": start,
        },
    )


def valid(rows, pool):
    if not isinstance(rows, list) or not 0 < len(rows) <= 15:
        return False
    for row in rows:
        if not isinstance(row, dict):
            return False
        s, a, n = row.get("source"), row.get("start"), row.get("frames")
        if (
            not isinstance(s, str)
            or s not in pool
            or type(a) != int
            or type(n) != int
            or a < 0
            or n <= 0
            or a + n > LENGTH[s]
        ):
            return False
    return sum(r["frames"] for r in rows) == 135


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--origins",
        type=Path,
        default=Path(__file__).with_name("fixtures") / "feedback_pilot_origins.json",
    )
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument(
        "--review-evidence", choices=("on", "off", "both"), default="both"
    )
    parser.add_argument(
        "--stop-feedback", choices=("on", "off", "both"), default="both"
    )
    args = parser.parse_args()
    origins = read(args.origins)
    allowed = {"on": "1", "off": "0", "both": "10"}
    groups = [
        g
        for g in GROUPS
        if g[1] in allowed[args.review_evidence] and g[3] in allowed[args.stop_feedback]
    ]
    jobs = [(g, n) for n in [*TASKS, *(r[0] for r in ROWS)] for g in groups]
    random.Random(2811).shuffle(jobs)

    def run(job):
        try:
            run_job(args.output, origins, *job)
            print("done", *job, flush=True)
        except (
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as exc:
            print("FAILED", *job, type(exc).__name__, str(exc)[:200], flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(run, jobs))
    if any(not (args.output / g / n / "final.json").exists() for g, n in jobs):
        raise SystemExit("incomplete cells")


if __name__ == "__main__":
    main()
