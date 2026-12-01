import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from action_io import checked_json
from media_tools import ff, save
from model_request import Gateway


def run(root, raw, early, late):
    root.mkdir(exist_ok=True)
    g = Gateway(root)
    g.set_budget("probe", 9, 60000)

    def probe(sub, sound):
        key = f"probe-{int(sub)}-{int(sound)}"
        f = root / (key + ".mp4")
        vf = "scale=768:-2,fps=20" + (
            "" if sub else ",drawbox=x=0:y=ih*0.82:w=iw:h=ih*0.18:c=black:t=fill"
        )
        ff(
            "-i",
            raw,
            "-vf",
            vf,
            "-map",
            "0:v:0",
            *(["-map", "0:a:0", "-c:a", "aac", "-b:a", "80k"] if sound else ["-an"]),
            "-c:v",
            "libx264",
            "-crf",
            19,
            "-map_metadata",
            "-1",
            f,
        )
        prompt = (
            "观察附件。只判断"
            + early
            + "、"
            + late
            + '两个区间实际在讲话的主体。左右均指画面位置。两个区间的结果允许相同，实在看不清请写 unclear。JSON {early:"left/right/both/neither/unclear",late:"left/right/both/neither/unclear",early_evidence:"短句",late_evidence:"短句"}。请分别核实两人的口型是否有连续变化。'
        )
        return checked_json(
            g,
            key,
            prompt,
            lambda x: all(
                x.get(k) in ("left", "right", "both", "neither", "unclear")
                for k in ["early", "late"]
            ),
            [f],
            limit=850,
        )

    with ThreadPoolExecutor(2) as ex:
        jobs = {
            (sub, sound): ex.submit(probe, sub, sound)
            for sub in (True, False)
            for sound in (True, False)
        }
        rows = [
            {"captions": sub, "audio": sound, "result": job.result()}
            for (sub, sound), job in jobs.items()
        ]
    save(root / "results.json", rows)


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4])
