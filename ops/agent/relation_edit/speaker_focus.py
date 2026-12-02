"""Whole-shot attribution of a mouth interval, without showing a tracked point or desired speaker."""

import hashlib
import re
from pathlib import Path

from action_io import UnresolvedDraft, compact, fn, native_action
from request_budget import BudgetExceeded
from model_request import MediaInputRejected
from dialogue_loop import board, indexed_frames
from media_tools import read, save, sha


def actor_labels(actors):
    # Keep anonymous source appearances separate from script-role IDs.
    return {
        role: re.sub(r"C[0-9]+", "", look).strip(" ：:()（）") or look
        for role, look in actors.items()
    }


def observed_role(appearance, actors):
    if not isinstance(appearance, str) or not appearance.strip():
        return "?"
    if appearance in ("?", "multiple"):
        return appearance
    # A strictly delimited location or motion annotation is evidence, not an alias.
    # Never discard an appearance discriminator, e.g. a blue hat, even inside brackets.
    suffix = re.fullmatch(r"(.+?)[（(]([^()（）]+)[）)]", appearance)
    if suffix:
        note = suffix[2].strip()
        if re.fullmatch(
            r"(?:站在|坐在|位于)[^，,。；;]{1,18}(?:[，,](?:嘴部|嘴巴|口型)[^，,。；;]{0,16})?(?:[，,]似在讲话)?|(?:嘴部|嘴巴|口型)(?:在动|开合|有张合变化|逐帧有张合变化)",
            note,
        ) and not re.search(
            r"帽|头饰|盔|发色|发型|蝴蝶结|条纹|围巾|穿着|戴|颜色|另一|不像|疑似换人|换成|旁边的|背后的",
            note,
        ):
            appearance = suffix[1].strip()
    roles = [
        role for role, label in actor_labels(actors).items() if appearance == label
    ]
    if len(roles) == 1:
        return roles[0]
    return "?" if roles else "unbound:" + appearance


def bind_observations(looks, actors):
    """Derive identities from the original visible labels, including older cached observations."""
    for row in looks.values():
        if "observation_status" not in row:
            row["observation_status"] = (
                "failed"
                if "observed_actor" not in row
                and row.get("primary") == "?"
                and ('"rule"' in row.get("why", "") or "预算不足" in row.get("why", ""))
                else "observed"
            )
        for label, role in (("observed_actor", "primary"), ("observed_other", "other")):
            if label in row:
                row[role] = observed_role(row[label], actors)
    return looks


def focus_read(gw, folder, slots, pool, actors):
    result = {}
    names = list(slots)
    labels = list(dict.fromkeys(actor_labels(actors).values()))
    for offset in range(0, len(names), 4):
        subset = names[offset : offset + 4]
        media = []
        for k in subset:
            s = slots[k]
            a, b = s["start"], s["end"]
            ns = sorted({a + round(i * (b - a - 1) / 11) for i in range(12)})
            sheet = folder / f"focus-{k}.jpg"
            board(
                [
                    (im, f"F{n - a}")
                    for n, im in zip(
                        ns, indexed_frames(Path(pool[s["source"]]["path"]), ns)
                    )
                ],
                sheet,
                3,
            )
            media.append(sheet)

        key = hashlib.sha256(
            compact(
                ["observed-appearance-v2", actors, [sha(p) for p in media]]
            ).encode()
        ).hexdigest()[:12]
        path = folder / ("focus-" + key + ".json")
        if path.is_file():
            result.update(bind_observations(read(path)["looks"], actors))
            continue
        actor = {"type": "string", "minLength": 1}
        obj = {
            "type": "object",
            "properties": {
                "primary": actor,
                "other": actor,
                "replay_motion": {
                    "type": "string",
                    "enum": ["stationary_speech", "visible_restart", "unknown"],
                },
                "why": {"type": "string", "minLength": 1},
            },
            "required": ["primary", "other", "replay_motion", "why"],
            "additionalProperties": False,
        }
        schema = fn(
            "describe_facing_speakers",
            "逐张登记全画面里最容易被读成讲话的角色。",
            {f"image{i + 1}": obj for i in range(len(subset))},
        )
        msg = (
            "你没有台词或预期说者。每张图是一段无声画面的连续采样。只看整个镜头，普通观众最容易看出谁在说话？"
            "比较所有人的嘴，尤其双人同框。不要只按谁在画面中央、谁是特写或谁在微笑；分清角色身份靠耳朵与头饰。"
            "位置、嘴部动作和判断理由写在why，primary、other只写可见外观。与给定外观确实一致才原样照录；其他演员自由写外观。勿填剧情角色或猜目录编号。如果多人争抢、都很可能在说填multiple；认不出或没见张合填?。"
            "另一个也在张嘴填other，无则?。若整段从头放会明显重置手势、举物、出入或全身动作，replay_motion填visible_restart；只有原地口型可自然接续才填stationary_speech。why说明双方变化及重置。已知外观名："
            + compact(labels)
        )
        try:
            name, args, reply = native_action(
                gw,
                "mouth-focus-" + key,
                msg,
                [schema],
                media=media,
                limit=2100,
                split_observation="describe_facing_speakers",
            )
        except (BudgetExceeded, UnresolvedDraft, MediaInputRejected) as err:
            kind = "invalid_observation"
            if isinstance(err, BudgetExceeded):
                kind = "budget"
            elif isinstance(err, MediaInputRejected):
                kind = "media_input"
            result.update(
                {
                    k: {
                        "primary": "?",
                        "other": "?",
                        "why": str(err),
                        "observation_status": "failed",
                        "failure_kind": kind,
                    }
                    for k in subset
                }
            )
            continue
        looks = {}
        for i, k in enumerate(subset):
            observation = args[f"image{i + 1}"]
            looks[k] = {
                **observation,
                "observation_status":"observed",
                "observed_actor": observation["primary"],
                "observed_other": observation["other"],
                "primary": observed_role(observation["primary"], actors),
                "other": observed_role(observation["other"], actors),
            }
        save(
            path,
            {
                "call_id": reply["tool_calls"][0]["id"],
                "calls": reply["tool_calls"],
                "tool": name,
                "looks": looks,
            },
        )
        result.update(looks)
    return result


def attribution(lines, cuts, slots, looks):
    from media_tools import expand

    mapped = expand(cuts)
    summary = []
    for i, line in enumerate(lines, 1):
        a, b = line["out"]
        clear = 0
        conflict = 0
        for source, n in mapped[a:b]:
            evidence = {
                looks[k]["primary"]
                for k, s in slots.items()
                if s["source"] == source
                and s["start"] <= n < s["end"]
                and looks[k]["primary"] != "?"
            }
            if evidence == {line["role"]}:
                clear += 1
            elif evidence:
                conflict += 1
        summary.append(
            {
                "line": i,
                "clear": clear,
                "conflict": conflict,
                "uncovered": b - a - clear - conflict,
            }
        )
    return summary
