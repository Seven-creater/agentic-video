"""Offer only the dialogue operations available in the current session."""

from omni_story.app.application.tools.actions import fn

NUM = {"type": "integer", "minimum": 0}
TEXT = {"type": "string", "minLength": 1}


def object_fields(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def array(items):
    return {"type": "array", "items": items}


def menu(sources, roles, current, source_slots, review_slots):
    source = {"type": "string", "enum": list(sources)}
    window = object_fields(source=source, start=NUM, end=NUM)
    shots = array(window)
    binding = object_fields(
        role={"type": "string", "enum": list(roles.values())},
        appearance=TEXT,
        shots=shots,
    )
    cue = object_fields(cue={"type": "integer", "minimum": 1}, shots=shots)
    tools = [
        fn(
            "edit_dialogue",
            "建立或局改剪辑。bindings为各发言角色选实际画面，支持多个证据窗口；cues只填需独立设计的句号。仅替换给出的角色或句号。start包含、end不含，均为源帧。",
            {"bindings": array(binding), "cues": array(cue)},
            optional=("bindings", "cues"),
        )
    ]
    if source_slots:
        tools.append(
            fn(
                "inspect_source",
                "查看一段源视频；可在同一响应提出多笔独立查看。",
                {**window["properties"], "question": {"type": "string"}},
                optional=("question",),
            )
        )
    if current and review_slots:
        tools.append(
            fn(
                "watch_cues",
                "带声补看成片句号。一次返回前4个有效编号，逐项列出待补看和越界项。",
                {"cues": array({"type": "integer", "minimum": 1})},
            )
        )
    if current:
        tools.append(
            fn(
                "finish",
                "冻结当前剪辑并说明判断。列出仍有疑问的句号，没有则填空数组。",
                {
                    "verdict": {
                        "type": "string",
                        "enum": ["ready", "with_limitations"],
                    },
                    "issues": array({"type": "integer", "minimum": 1}),
                    "reason": TEXT,
                },
            )
        )
    return tools
