"""Project reference events and previously observed source ranges into a new edit."""

from .experience import context as retrieve
from .experience import shot_facts
from .recorded_edit import checked_ids

REFERENCE_QUESTION = (
    "直接看这条原参考视频。按实际发生顺序，写故事摘要、稳定人物外观和场景内谁在向谁做什么，"
    "有无插镜、换人或延续、哪些画面依据看得出。按可见字幕保留关键原话；不能确认的声音或字幕写未知，禁止凭猜测补出台词。"
    "返回对象 summary、cast 与 segments；每段含原片起止秒、participants、dialogue、visual。"
)


def voice_rows(task):
    return [
        {
            "id": c["id"],
            "speaker": c["role"],
            "text": c["text"],
            "output_start": c["a"],
            "duration_frames": (c["speech"][1] + 1599) // 1600 - c["speech"][0] // 1600,
        }
        for c in task["cues"]
    ]


def bridge(model, observed, task):
    actors = set(task["cast"])
    cues = voice_rows(task)

    def validate(answer):
        if not isinstance(answer.get("events"), list) or not answer["events"]:
            raise ValueError("events 须是非空数组")
        events = {e["id"]: e for e in answer["events"]}
        if len(events) != len(answer["events"]):
            raise ValueError("叙事段编号重复")
        for e in events.values():
            if not isinstance(e["purpose"], str) or not e["purpose"]:
                raise ValueError("说明该段的画面用途")
            if not isinstance(e["actors"], list) or any(
                a not in actors for a in e["actors"]
            ):
                raise ValueError("actors 用配音角色名表示，未知留空")
        links = answer["turns"]
        expected = [c["id"] for c in cues]
        ids = [str(v["id"]).removeprefix("T") for v in links]
        if ids != [str(i) for i in expected]:
            raise ValueError(
                f"逐句编号必须依次为 {expected}；收到 {ids}。一句录音对应一项。"
            )
        for link, cue in zip(links, cues):
            listener = link["listener"]
            if link["event"] not in events or listener not in actors | {"?"}:
                raise ValueError(
                    "listener 是画面中的听者，用配音角色名或?；event 引用有效叙事段"
                )
            if listener == cue["speaker"] and link.get("mode") != "self_talk":
                raise ValueError(
                    f"第{cue['id']}句把说者填成了听者。根据对白确认受话者；无依据填?。"
                )
        return {
            "events": list(events.values()),
            "turns": [{**link, **cue} for link, cue in zip(links, cues)],
        }

    return model.ask(
        "join-reference-voice",
        "把原参考与目标改编录音对齐，供全库选镜和剪辑共用。保留原片人物关系和必要内容，"
        "容许改编的地点、道具、插镜单列。按叙事意图划段，数量自定，不把参考秒数当目标秒数。"
        "输出 events:[{id,purpose,actors,reference_evidence,substitutable}]（actors 用配音角色名），"
        "turns:[{id,event,listener,mode,visual_need}]。id沿用录音编号。speaker已锁定，listener专指被说话的人，"
        "面对面对白不能填发声者本人，画外或不明填?。mode 用 dialogue、narration 或 self_talk，"
        "自言自语才用self_talk。每句用一行写简短画面用途。不要自行加写剧情。",
        {"reference": observed, "cast": task["cast"], "voice": cues},
        validate,
        4500,
    )


def memory_snapshot(donor, reference_sha, library_sha):
    if (
        donor["donor_reference_sha256"] == reference_sha
        or donor["library_sha256"] != library_sha
    ):
        raise ValueError("记忆捐赠片须不同，素材索引版本须一致")
    records = []
    for item in donor["records"]:
        if item["kind"] not in ("case", "fact"):
            raise ValueError("本次只接受案例与源画面事实")
        records.append(dict(item, revision=1, ref=donor["donor"] + "/" + item["id"]))
    return {"records": records}


def memories(snapshot, goal, sources):
    cases = retrieve(snapshot, "scene", goal)["cases"]
    windows = {}
    for key, source in sources.items():
        facts = shot_facts(snapshot, source)
        if facts:
            windows[key] = facts
    return {"previous_cases": cases, "observed_source_ranges": windows}


def nominate(model, stage, instruction, payload, allowed, limit):
    count = min(len(allowed), limit)
    scene_numbers = {}
    for key in allowed:
        if key.startswith("s") and key[1:].isascii() and key[1:].isdigit():
            number = int(key[1:])
            scene_numbers[number] = None if number in scene_numbers else key

    def validate(answer):
        ids = answer["ids"]
        if isinstance(ids, list):
            ids = [
                scene_numbers.get(int(v), v)
                if (
                    type(v) is int or isinstance(v, str) and v.isascii() and v.isdigit()
                )
                else v
                for v in ids
            ]
        return checked_ids(ids, allowed, count, count)

    return model.ask(
        stage,
        instruction + f" 选{count}个不同编号，返回 JSON 对象 ids。",
        payload,
        validate,
        2600,
    )
