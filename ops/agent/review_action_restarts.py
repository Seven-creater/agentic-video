"""Resolve action-review reports against actual output frames and movements on both sides."""

import subprocess

from performance_evidence import disjoint_windows
from repair_dialogue_performance import watch

from omni_story.library.state import write_json


def attribute(film, folder, review, ledger):
    folder.mkdir(parents=True, exist_ok=True)
    length = ledger[-1]["output"][1]
    findings = []
    reported = review.get("restarts") if isinstance(review, dict) else None
    if not isinstance(reported, list):
        return {
            "unresolved": True,
            "findings": [],
            "unapproved_frames": sum(r["unapproved"] for r in ledger),
        }
    for j, r in enumerate(reported):
        try:
            first = float(r["first_s"])
            again = float(r["again_s"])
        except (KeyError, TypeError, ValueError):
            findings.append({"reported": r, "status": "unlocated"})
            continue
        times = disjoint_windows(first, again, length)
        if not times or any(b - a < 3 for a, b in times):
            findings.append({"reported": r, "status": "unlocated"})
            continue
        source = []
        for a, b in times:
            source.append(
                [
                    row["cut"]
                    for row in ledger
                    if row["output"][0] < b and a < row["output"][1]
                ]
            )
        m = min(b - a for a, b in times)
        # Clip durations and frame rate match. No repeating the shorter clip or freezing the last frame.
        a, b = times[0][0], times[1][0]
        clip = folder / f"comparison-{j}.mp4"
        if not clip.exists():
            filters = (
                f"[0:v]split[l][r];[l]trim=start_frame={a}:end_frame={a + m},setpts=PTS-STARTPTS,scale=400:224[l1];"
                f"[r]trim=start_frame={b}:end_frame={b + m},setpts=PTS-STARTPTS,scale=400:224[r1];[l1][r1]hstack,drawbox=x=0:y=ih*0.76:w=iw:h=ih*0.24:color=black:t=fill[v]"
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(film),
                    "-filter_complex",
                    filters,
                    "-map",
                    "[v]",
                    "-an",
                    "-threads",
                    "1",
                    str(clip),
                ],
                check=True,
            )
        prompt = (
            "左右是同一成片两个不重叠时段的同步对比。一边先独立描述起始姿态、发生的动作和终点，再核查是否清楚看见同一显著动作从头重演。"
            '相似静态构图、咀嚼或说话的正常连续节律只记 ordinary。返回JSON {"verdict":"restart或ordinary或uncertain","motion":"左右各自的轨迹依据"}。'
        )
        decision = watch(folder, "judge-" + str(j), clip, prompt, fps=12)
        if isinstance(decision, list) and len(decision) == 1:
            decision = decision[0]
        status = (
            decision.get("verdict", "uncertain")
            if isinstance(decision, dict)
            else "uncertain"
        )
        if status not in ("restart", "ordinary", "uncertain"):
            status = "uncertain"
        findings.append(
            {
                "reported": r,
                "status": status,
                "verification": decision,
                "inspected_frames": [[a, a + m], [b, b + m]],
                "cuts": source,
            }
        )
    result = {
        "unapproved_frames": sum(r["unapproved"] for r in ledger),
        "findings": findings,
        "unresolved": any(x["status"] in ("uncertain", "unlocated") for x in findings),
    }
    write_json(folder / "attribution.json", result)
    return result
