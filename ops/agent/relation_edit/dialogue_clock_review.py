"""Recover missing or mixed coarse ASR intervals on a verified reference-aligned dub."""

from action_io import compact, checked_json
from dialogue_loop import board, indexed_frames
from media_tools import ff, save


def reconcile(
    gateway, folder, reference, audio, total, draft, clock, actors, narrative=None
):
    ref_dub = folder / "reference-with-locked-dub.mp4"
    ff(
        "-i",
        reference,
        "-i",
        audio,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c",
        "copy",
        ref_dub,
    )
    marks = list(range(0, total, 12))
    pages = []
    for start in range(0, len(marks), 15):
        ns = marks[start : start + 15]
        p = folder / f"reference-clock-{start}.jpg"
        board(
            [(im, f"OUT F{n}") for n, im in zip(ns, indexed_frames(reference, ns))],
            p,
            3,
        )
        pages.append(p)
    prompt = (
        "你在制作前核对剧本。看原片画面、原字幕、固定配音。把真正说出的中文发言按同一人的一口气整理成台词及成片30fps区间。"
        "旧ASR时钟可能把停顿算进发言、漏了后半句话或跨说者，上一轮的推测可能错。检查最后一句到全片末尾。"
        "只登记剧情人物实际要出镜讲话的句子，画外叙述、歌词和纯动作跳过；没有适用对白可返回空数组。保留一句有意义的发言（允许停顿），明显的沉默/纯插镜不要计入时长。有争议用?。"
        "字幕只能辅助，谁在说不能仅凭切到哪张脸。统计口型时会用你给的帧段；说完的静默请剔除，尽可能给准确的起止。"
        '按顺序 JSON {"lines":[{"out":[开始帧,结束帧不含],"role":"角色ID或?","heard":"实际中文台词","why":"具体依据或存疑"}],"uncertain":"还有哪些没把握"}。'
        + compact(
            {
                "全片帧数": total,
                "叙事结构": narrative,
                "角色": actors,
                "ASR": clock,
                "上轮按ASR区间观察": draft,
            }
        )
    )

    def valid(v):
        end = 0
        if not isinstance(v.get("lines"), list):
            raise ValueError("需要已核对白")
        for item in v["lines"]:
            a, b = item["out"]
            if (
                type(a) != int
                or type(b) != int
                or not end <= a < b <= total
                or item["role"] not in {*actors, "?"}
                or not item["heard"].strip()
                or not item["why"].strip()
            ):
                raise ValueError(
                    f"需顺序、互不覆盖的整数帧，上条结束 {end}，全片 {total}。可用 ? 记存疑"
                )
            end = b
        return True

    result = checked_json(
        gateway, "mouth-dialogue-clock", prompt, valid, [ref_dub, *pages], limit=3200
    )
    save(folder / "dialogue-clock.json", result)
    return result
