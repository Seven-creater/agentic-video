"""Blindly review a rendered file for visible relationships and repeated performances."""

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from repair_dialogue_performance import proxy, watch

from omni_story.agent.recorded_edit import read
from omni_story.library.state import write_json


def review(film, folder, phases, legend):
    folder.mkdir(parents=True, exist_ok=True)
    silent = proxy(film, folder / "silent.mp4", True)
    audible = proxy(film, folder / "sound.mp4", False)
    scale = [
        [i, round(p["start"] / 30, 2), round(p["end"] / 30, 2)]
        for i, p in enumerate(phases)
    ]
    who = (
        "静音独立看片。候选角色外观图例 "
        + str(legend)
        + "。逐段 "
        + str(scale)
        + "，报告从画面能看出互相交流的主体，单独出现或路过并不能证明交流，不清楚请写空数组。不要猜作者目的。"
        '输出JSON {"segments":[{"phase":段序号,"pair":["外观代号"],"evidence":"带秒数的站位或动作"}],"continuing":["首末交谈里都可见的同一个人"]}。'
    )
    action = (
        "静音看完整片。重点找观众真能看到某一有起因和结果的动作在后面的剪点倒回前态，又重演一遍。"
        "列出第一次和重来的一次各自的秒数、具体动作轨迹。普通对话正反打、固定近景再次出现、连续动作换角度分开描述。"
        '看不清就标不确定，勿只凭相同人物构图报重播。返回 JSON {"restarts":[{"first_s":秒,"again_s":秒,"action":"真实看见的动作"}],"uncertain":[],"ordinary_returns":[],"opening":"简述开头顺序"}。'
    )
    sound = (
        "带声连看这一整条。用观众的角度描述开头谁在听谁在回，中间是否靠画面交代换人。"
        "列举画面倒放回头、说听人混淆、对不上对白的明确看点，写秒数和依据。无充分依据就写未确认。返回JSON含opening,change,issues。"
    )

    def see(task):
        return watch(folder, *task)

    tasks = [
        ("participants", silent, who, 8),
        ("action", silent, action, 12),
        ("sound", audible, sound, 8),
    ]
    with ThreadPoolExecutor(3) as workers:
        result = dict(zip(("participants", "action", "sound"), workers.map(see, tasks)))
    write_json(folder / "review.json", result)
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("film", "output", "intent", "manifest", "server"):
        p.add_argument("--" + key, type=Path, required=True)
    a = p.parse_args()
    if not os.environ.get("DASHSCOPE_API_KEY"):
        os.environ["DASHSCOPE_API_KEY"] = read(a.server.with_name("credentials.json"))[
            "DASHSCOPE_API_KEY"
        ]
    review(a.film, a.output, read(a.manifest)["phases"], read(a.intent)["legend"])
