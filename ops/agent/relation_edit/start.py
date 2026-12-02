from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json, os
from action_io import checked_json
from handoff import scene_fields, reference_record
from model_request import Gateway
from media_tools import read, save, sha

r = Path(os.environ["EDIT_RUN_DIR"])
r.mkdir(parents=True, exist_ok=True)
lib = read(Path(os.environ["VIDEO_CATALOG"]))
gw = Gateway(r)
prefix = os.environ.get("EDIT_RUN_KEY", r.name)


def asr_file():
    return Path(os.environ["REFERENCE_ASR"])


for label in ("A", "B", "common"):
    gw.set_budget(
        prefix + "-" + label + "-",
        int(os.environ.get("EDIT_CALL_LIMIT", 24)),
        int(os.environ.get("EDIT_TOKEN_LIMIT", 125000)),
    )
gw.set_budget(prefix + "-", 36, 300000)


def compact(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def ask(key, question, media=(), limit=1450, validate=None):
    return checked_json(gw, prefix + "-" + key, question, validate, media, limit)


def run():
    ref = Path(os.environ["EDIT_INPUT_DIR"]) / "reference.mp4"
    asr = read(asr_file())
    assert asr["source_sha256"] == sha(ref)
    transcript = [
        [v["source_start_s"], v["source_end_s"], v["text"]] for v in asr["segments"]
    ]
    refbrief = ask(
        "reference",
        "独立看原片，结合原始ASR时间和画面字幕："
        + compact(transcript)
        + "。识别对白与叙事变化。返回 JSON 含 story（一句话）、beats（谁先与谁互动，后来与谁，收尾关系）、voice（按源片时间列出台词或听不清，谁说的）。ASR可能误听，清楚可见的字幕优先。只记参考片；总字数不超过350字。",
        [ref],
        2100,
        lambda o: all(k in o for k in ("story", "beats", "voice")),
    )
    if os.environ.get("REFERENCE_RECORD"):
        refbrief = {
            **refbrief,
            "逐场逐句来源": reference_record(
                read(Path(os.environ["REFERENCE_RECORD"]))["record"]
            ),
        }
    save(r / "reference.json", refbrief)

    def choose(k, task, opts, n0, n1):
        q = (
            task
            + '。从目录中选真实编号。输出 JSON {"picks":["编号"],"why":"简短理由"}。'
            + f"选{n0}到{n1}个不同编号。原声固定，不可改词，自选演员。"
            + compact(refbrief)
            + " 目录 "
            + compact(opts)
        )
        return ask(
            k,
            q,
            limit=1500,
            validate=lambda o: (
                isinstance(o.get("picks"), list)
                and n0 <= len(o["picks"]) <= n1
                and all(k in opts for k in o["picks"])
                and len(set(o["picks"])) == len(o["picks"])
            ),
        )

    sc = {k: scene_fields(v) for k, v in lib["scenes"].items()}
    ks = sorted(sc)
    pages = [ks[i : i + 65] for i in range(0, len(ks), 65)]

    def nominate(i):
        return choose(
            "page" + str(i),
            "你是唯一剪辑师。从本页提名能配原声、用互动与剪辑表达这条参考的场景",
            {k: sc[k] for k in pages[i]},
            1,
            4,
        )

    with ThreadPoolExecutor(3) as ex:
        noms = list(ex.map(nominate, range(len(pages))))
    ids = [k for z in noms for k in z["picks"]]
    scenes = choose(
        "scenes", "选择合用场景供下一步选具体窗口", {k: sc[k] for k in ids}, 2, 6
    )
    opts = {
        k: [v["frames"], v["people"], str(v["action"])[:220], str(v["speech"])[:120]]
        for k, v in lib["windows"].items()
        if k.split(":")[0] in scenes["picks"]
    }
    sel = choose(
        "windows",
        "挑一组可从头剪到结尾的真实素材窗口，考虑同场反打与跨场衔接",
        opts,
        min(6, len(opts)),
        min(12, len(opts)),
    )
    save(
        r / "common.json",
        dict(
            pages=pages,
            nominations=noms,
            scenes=scenes,
            windows=sel,
            reference=refbrief,
        ),
    )
    print("shared slate", sel, flush=True)


if __name__ == "__main__":
    run()
