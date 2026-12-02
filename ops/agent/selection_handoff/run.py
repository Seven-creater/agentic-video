from pathlib import Path
import json, sys, os
from handoff import check_list, reference_record, scene_fields, scene_index_row, catalogue_pages
from action_io import checked_json
from concurrent.futures import ThreadPoolExecutor
from media_tools import read, save, sha
from model_request import Gateway
from task_context import experience_packet

root = Path(os.environ["SELECTION_RUN_DIR"])
catalog_file = Path(os.environ["VIDEO_CATALOG"])
refdir = Path(os.environ["REFERENCE_RECORDS"])
catalog = read(catalog_file)
gateway = Gateway(root)
gateway.set_budget(
    "handoff-",
    int(os.environ.get("HANDOFF_CALLS", 64)),
    int(os.environ.get("HANDOFF_TOKENS", 700000)),
)


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def ask(tag, prompt, check, repair_context=None):
    return checked_json(
        gateway,
        "handoff-" + tag,
        prompt,
        check,
        limit=2300,
        attempts=2,
        repair_context=repair_context,
    )


def brief(film):
    return reference_record(read(refdir / film / "scoped-local.json")["record"])


intro = (
    "你是唯一的剪辑师，按参考实际的对白、叙述或视觉段落挑可组合的动画素材。发言顺序和关系由参考给出，原素材可以完全是另一件事；"
    "角色外观可以另选，参考切段数不是必须找的地点数。可以靠配音、反打与重排；不必逐字找动作或情绪。"
    "主要关系优先，无法取证写不确定。编号 s 开头的素材目录与参考内部场次是两个命名空间。参考工作记录 "
)
page_ids = sorted(catalog["scenes"])
compact_index = os.environ.get("HANDOFF_GROUPS", "AB") == "B"
pages = catalogue_pages(catalog["scenes"]) if compact_index else [page_ids[i : i + 65] for i in range(0, len(page_ids), 65)]


def nominate(job):
    film, idx = job
    folder = root / film
    describe = scene_index_row if compact_index else scene_fields
    rows = {k: describe(catalog["scenes"][k]) for k in pages[idx]}
    max_picks = 4 if compact_index else 3
    q = (
        intro
        + compact(brief(film))
        + compact(experience_packet("scene", brief(film), {}))
        + " 本页场景目录 "
        + compact(rows)
        + (
            (
                "。本页选0至4个，允许空页。紧凑目录依次列演员、地点和两段动作摘录。优先可借原对白、反打、镜头重排表达主线的一组。场面或情绪不完全相同也可用。"
                if compact_index
                else "。只从本页选1至3个。"
            )
            + '输出 JSON {"picks":[{"id":"素材场号","use":"可能承担哪段关系",'
            '"evidence":"目录具体描写支持什么","gap":"还看不出来什么"}]}。每栏一句话，区分目录事实和拟用方法。'
        )
    )

    def repair(draft, error):
        # Re-send only when IDs are valid and only declared fields were omitted.
        issues = error.issues
        if not issues or any(
            "missing" not in issue or "id" not in issue for issue in issues
        ):
            return None
        choices = [v["id"] for v in draft["picks"]]
        if any(k not in rows for k in choices):
            return None
        return (
            "修复已选本页候选的缺字段。沿用这些ID和原用途，返回含 picks 的完整 JSON；"
            "每项含 id,use,evidence,gap。"
            + compact(
                {"参考": brief(film), "这些候选的目录": {k: rows[k] for k in choices}}
            )
        )

    val = ask(
        f"{film}-page{idx}",
        q,
        lambda o: check_list(o, rows, max_picks, ["use", "evidence", "gap"], nmin=0 if compact_index else 1),
        repair_context=repair,
    )
    save(folder / f"page{idx}.json", val)
    print("page", film, idx, flush=True)


def branch(job):
    film, grp = job
    folder = root / film
    target = folder / grp
    notes = [
        v for i in range(len(pages)) for v in read(folder / f"page{i}.json")["picks"]
    ]
    opts = {n["id"]: catalog["scenes"][n["id"]] for n in notes}
    q = intro + compact(brief(film)) + " 各页已提名的场景目录 " + compact(opts)
    if grp == "B":
        q += " 提名时逐候选留下的用途、依据与未核实点 " + compact(notes)
    q += (
        "。从中选择最有希望合用的1至4个场景。只按组合能否讲清主要互动和人物延续做判断；原场面可重配。"
        '输出 JSON {"picks":[{"id":"素材场号","use":"该场可怎样用","gap":"还要核实什么"}]}。'
    )
    if not notes:
        for artifact in ("scenes", "windows"):
            save(
                target / (artifact + ".json"),
                {"picks": [], "gap": "已看所有目录页，未提名可组合的场景"},
            )
        save(target / "offered.json", [])
        return
    if compact_index and len(pages) == 1:
        val = {"picks": notes}
    else:
        val = ask(f"{film}-{grp}-scenes", q, lambda o: check_list(o, opts, 4, ["use", "gap"]))
    save(target / "scenes.json", val)
    selected = {x["id"] for x in val["picks"]}
    windows = {
        k: [round(v["end"] - v["start"], 2), v["people"], v["action"], v["speech"]]
        for k, v in catalog["windows"].items()
        if k.split(":")[0] in selected
    }
    save(target / "offered.json", list(windows))
    q = (
        intro
        + compact(brief(film))
        + " 当前入选场景与用途 "
        + compact(val)
        + " 可选窗口：[时长秒,原人物,动作,嘴部或对白线索] "
        + compact(windows)
        + "。交给后续剪辑最多4个完整窗口，按拟使用次序。以能让观众认出谁和谁交谈、哪里沿用同一人为优先，"
        '合理的不同拍法均可。输出 JSON {"picks":[{"id":"实际窗口号","use":"叙事用途；哪位参考人物用哪个动画外观扮演","evidence":"依据与疑点"}],'
        '"gap":"如果缺素材，说清还缺什么；够用可写够用"}。选1至4个不同窗口。'
    )
    q += compact(experience_packet("scene", brief(film),
                                   {k: catalog["windows"][k] for k in windows}))
    wins = ask(
        f"{film}-{grp}-windows",
        q,
        lambda o: check_list(o, windows, 4, ["use", "evidence"], require_gap=True),
    )
    save(target / "windows.json", wins)
    print("branch", film, grp, [x["id"] for x in wins["picks"]], flush=True)


if __name__ == "__main__":
    films = sys.argv[1:] or sorted(
        p.name for p in refdir.iterdir() if (p / "scoped-local.json").is_file()
    )
    save(
        root / "protocol.json",
        {
            "catalog_sha256": sha(catalog_file),
            "scenes": len(page_ids),
            "windows": len(catalog["windows"]),
            "pages": pages,
            "reference_sha256": {
                k: sha(refdir / k / "scoped-local.json") for k in films
            },
            "freeze_before_call": True,
            "allowed_model": "glm-5.3-flash",
            "limits": {
                "page": len(pages),
                "compact_index": compact_index,
                "shortlist": int(not (compact_index and len(pages) == 1)),
                "windows": 1,
                "max_attempts_per_step": 2,
                "max_output_per_request": 2300,
                "scenes": 4,
                "windows": 4,
            },
            "difference": "仅缩场请求是否收到本次各页逐候选理由（用途、来源、缺口），两组共享完成的页提名；选窗继续接收各自缩场输出与原目录。顺序相同。",
            "rubric": {
                "03": [
                    "可见货品/交易空间",
                    "能从第一组镜头区分供货者与来客",
                    "选中窗口内存在可识别的同一买卖双方供往返对白，非只见旁人或拟配音",
                ],
                "23": [
                    "开场两位有互动证据",
                    "后段与开场共用一个可辨别外观",
                    "新搭档与开场搭档可区分且与留下的人有互动；第三人旁观或一闪而过不算",
                ],
            },
            "assessment": "冻结后按提案顺序看完整静音源窗口，给可证/部分或存疑/无。可组合性另列，不按认可片镜号判。每片每组一次，未计原参考上轮成本。",
        },
    )
    for k in films:
        save(root / k / "reference-projection.json", brief(k))
    with ThreadPoolExecutor(3) as ex:
        list(ex.map(nominate, [(k, i) for i in range(len(pages)) for k in films]))
    with ThreadPoolExecutor(3) as ex:
        list(
            ex.map(
                branch,
                [(k, g) for k in films for g in os.environ.get("HANDOFF_GROUPS", "AB")],
            )
        )
