"""Shared JSON and native call loop. Keep raw drafts out of published state."""

import fcntl
import json
from contextlib import contextmanager
from copy import deepcopy

from omni_story.agent.tool_contract import (
    Rejected,
    call_receipts,
    parse_call,
    parse_record,
    validate,
)
from omni_story.app.infrastructure.media import read, save


@contextmanager
def run_lock(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "run.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def checked_json(
    gateway, key, prompt, check, media=(), limit=1800, attempts=3, repair_context=None
):
    feedback = ""
    for attempt in range(attempts):
        tag = key if not attempt else f"{key}-fix{attempt}"
        answer = gateway.call(tag, "glm", prompt + feedback, media, limit=limit)
        choice = answer["choices"][0]
        try:
            value = parse_record(choice)
            if check and check(value) is False:
                raise ValueError("参数没有通过该任务的范围或字段检查")
            return value
        except (ValueError, KeyError, TypeError) as error:
            raw = choice["message"].get("content") or ""
            feedback = "\n未执行。上次草稿 " + raw + "\n错误 " + str(error)
            if choice.get("finish_reason") == "length":
                feedback = (
                    "\n上次输出截断，未发表。各项依据请只写一句，限于请求的区间与字段。"
                )
            if repair_context and isinstance(error, Rejected):
                scoped = repair_context(value, error)
                if scoped:
                    prompt = scoped
            save(
                gateway.root / "ledger" / tag / "rejected.json",
                {
                    "draft": raw,
                    "error": str(error),
                    "finish_reason": choice.get("finish_reason"),
                },
            )
    raise ValueError(key + feedback[-650:])


def fn(name, description, properties, optional=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": [key for key in properties if key not in optional],
                "additionalProperties": False,
            },
        },
    }


def search_gap_fields():
    text = {"type": "string", "minLength": 1}
    return {
        "pool_gap": {
            **text,
            "description": "观众还看不懂哪段人物关系、动作含义或说话归属；缺同款表情道具本身不足以补搜",
        },
        "pool_alternative": {
            **text,
            "description": "用哪段现有画面配原声、重排、反打或换入点，观众仍会误解什么？无候选可直说",
        },
    }


def revise_cuts(draft, args, revision):
    if args["revision"] != revision:
        raise ValueError(f"stale_draft: 当前版本 {revision}")
    proposal = deepcopy(draft)
    edits = {}
    for change in args["changes"]:
        row = change["row"]
        if row in edits or not 1 <= row <= len(proposal["cuts"]):
            raise ValueError(f"草稿 {revision} 中无此刀或重复修改 {row}")
        edits[row] = change["replace_with"]
    proposal["cuts"] = [
        new for i, old in enumerate(proposal["cuts"], 1) for new in edits.get(i, [old])
    ]
    return proposal


def review_scope(state):
    watch = state.get("watch") or {}
    if watch.get("kind") == "cut":
        return {
            "movie_sha": watch["movie_sha"],
            "revision": state["revision"],
            "range": list(watch["range"]),
        }


def review_patch_tool(schema, revision):
    fields = schema["function"]["parameters"]["properties"]
    return fn(
        "amend_review",
        "局部修改上一份未发表复看报告。选择需要更新的字段，未提交的沿用。时间坐标沿用原报告。",
        {
            "revision": {"type": "integer", "const": revision},
            "changes": {
                "type": "object",
                "properties": fields,
                "minProperties": 1,
                "additionalProperties": False,
            },
        },
    )


def rejection_messages(msg, receipt):
    # The raw proposal already appears in the native call history. Store the
    # complete checkpoint locally without duplicating it in every repair turn.
    public = {k: v for k, v in receipt.items() if k != "review_draft"}
    if msg.get("tool_calls"):
        return call_receipts(msg, public)
    return [{"role": "user", "content": compact(public)}]


class UnresolvedDraft(ValueError):
    def __init__(self, receipt, history):
        self.receipt, self.history = receipt, history
        super().__init__(str(receipt["error"]))


def interrupted_action(root, key, attempts=3):
    """Recover only acknowledged rejections, never bypass an uncertain send."""
    saved = None
    for i in range(attempts):
        tag = key if not i else f"{key}-fix{i}"
        location = root / "ledger" / tag
        failure = location / "rejected.json"
        if not failure.is_file():
            break
        # A throttled wire attempt has no decision; use the response carrying choices.
        choices = next(
            (
                reply
                for path in reversed(sorted(location.glob("response*.json")))
                if (reply := read(path)["response"].get("choices"))
            ),
            None,
        )
        if not choices:
            raise ValueError(f"拒绝回执缺原生响应: {tag}")
        msg = choices[0]["message"]
        receipt = read(failure)
        history = list(read(location / "request.json").get("history", []))
        history += rejection_messages(msg, receipt)
        saved = {"pending": receipt, "history": history, "attempt": i + 1, "key": key}
    return saved


def native_action(
    gateway,
    key,
    prompt,
    schemas,
    verify=None,
    media=(),
    limit=2600,
    history=(),
    attempts=3,
    pending=None,
    batch_inspections=False,
    batch_searches=False,
    batch_reviews=False,
    batch_reads=(),
    independent_reads=(),
    rejected_hint=None,
    split_observation=None,
    text_only_repairs=False,
    grow_truncated_output=False,
    start_attempt=0,
    review_target=None,
):
    history = list(history)
    retry_without_media = (
        start_attempt > 0
        and (pending or {}).get("next_media") == "reuse_text_observations"
    )
    draft = (pending or {}).get("draft")
    revision = (pending or {}).get("draft_revision", 0)
    review_schema = next(
        (tool for tool in schemas if tool["function"]["name"] == "record_review"), None
    )
    review = (pending or {}).get("review_draft")
    if review and (
        not review_target or review["target"] != review_target or not review_schema
    ):
        raise ValueError("stale_review: 拒绝回执与当前复看目标不匹配")
    next_limit = limit
    if grow_truncated_output and (
        (pending or {}).get("finish_reason") == "length"
        or (pending or {}).get("output_truncated")
    ):
        next_limit = min(
            8192, max(limit, (pending or {}).get("output_limit", limit) * 2)
        )
    if start_attempt >= attempts:
        raise UnresolvedDraft(pending, history)
    for attempt in range(start_attempt, attempts):
        offered = list(schemas)
        if review:
            offered[offered.index(review_schema)] = review_patch_tool(
                review_schema, review["revision"]
            )
        update = None
        edit = next(
            (s for s in schemas if s["function"]["name"] == "submit_timeline"), None
        )
        assembly = next(
            (s for s in schemas if s["function"]["name"] == "assemble"), None
        )
        anchored = next(
            (s for s in schemas if s["function"]["name"] == "assemble_on_audio"), None
        )
        if anchored and draft is not None and "groups" in draft:
            group = anchored["function"]["parameters"]["properties"]["groups"]["items"]
            offered.append(
                fn(
                    "replace_draft_group",
                    "只更正尚未发表首剪的某一组，其他组沿用。group_number从1起。",
                    {
                        "revision": {"type": "integer", "const": revision},
                        "group_number": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": len(draft["groups"]),
                        },
                        "group": group,
                    },
                )
            )
        if assembly and draft is not None and "cuts" in draft:
            row = assembly["function"]["parameters"]["properties"]["cuts"]["items"]
            fields = row["properties"]
            offered.append(
                fn(
                    "patch_submission",
                    "只更正未提交首剪的指定行，其余刀沿用原草稿。row从1起。",
                    {
                        "revision": {"type": "integer", "const": revision},
                        "changes": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "row": {"type": "integer", "minimum": 1},
                                    **fields,
                                },
                                "required": ["row"],
                                "minProperties": 2,
                                "additionalProperties": False,
                            },
                        },
                    },
                )
            )
        if draft is not None and edit:
            cuts = edit["function"]["parameters"]["properties"]["cuts"]
            changes = {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"row": {"type": "integer"}, "replace_with": cuts},
                    "required": ["row", "replace_with"],
                    "additionalProperties": False,
                },
            }
            source_field = (
                cuts.get("items", {})
                .get("properties", {})
                .get("source", {"type": "string"})
            )
            pick = {
                "type": "object",
                "properties": {
                    "row": {"type": "integer", "minimum": 1},
                    "source": source_field,
                    "start": {"type": "integer", "minimum": 0},
                },
                "required": ["row", "source", "start"],
                "additionalProperties": False,
            }
            offered.append(
                fn(
                    "set_source_start",
                    "保留所有成片剪点和其他刀，只为指定刀改源窗及源起帧。仅适合所选窗足以容纳原刀长。",
                    {
                        "revision": {"type": "integer"},
                        "changes": {"type": "array", "minItems": 1, "items": pick},
                    },
                )
            )
            offered.append(
                fn(
                    "amend_draft",
                    "仅修改上一份草稿指定刀，编号从1起、绑定revision。replace_with中end是整部片的绝对帧；若工具提供frames也可只用刀长。一刀可拆并。",
                    {"revision": {"type": "integer"}, "changes": changes},
                )
            )
        tag = key if attempt == 0 else f"{key}-fix{attempt}"
        files = () if retry_without_media else media
        wire = gateway.root / "ledger" / tag / "request.json"
        if wire.is_file():
            # The gateway checks the complete signature, including media hashes, before
            # reusing or settling an existing key. Rebuild the original wire payload.
            recorded = read(wire)
            prompt, offered, next_limit = (
                recorded["prompt"],
                recorded["tools"],
                recorded["max_tokens"],
            )
            history = list(recorded.get("history", []))
            if not recorded["media"]:
                files = ()
        answer = gateway.call(
            tag, "glm", prompt, files, tools=offered, limit=next_limit, history=history
        )
        choice = answer["choices"][0]
        msg = choice["message"]
        args = None
        name = None
        try:
            calls = msg.get("tool_calls") or []
            if choice.get("finish_reason") == "length":
                raise ValueError("output_truncated: 工具输出被截断，未执行")
            kinds = {c["function"]["name"] for c in calls}
            read_batches = {tool: (tool + "_batch", "jobs") for tool in batch_reads}
            if batch_inspections:
                read_batches["inspect_source"] = ("inspect_sources", "inspections")
            if batch_searches:
                read_batches["search_windows"] = ("parallel_search", "queries")
            if batch_reviews:
                read_batches["look_current"] = ("look_ranges", "reads")
            mixed = len(kinds) > 1 and kinds.issubset(independent_reads)
            if len(calls) > 1 and (
                mixed or (len(kinds) == 1 and kinds <= read_batches.keys())
            ):
                if len({call["id"] for call in calls}) != len(calls):
                    raise ValueError("重复调用编号")
                jobs = []
                for call in calls:
                    try:
                        name, args = parse_call(
                            {**choice, "message": {**msg, "tool_calls": [call]}},
                            offered,
                        )
                        if verify:
                            verify(name, args)
                        jobs.append(
                            {
                                "id": call["id"],
                                "args": args,
                                **({"tool": name} if mixed else {}),
                            }
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        job = {"id": call["id"], "error": str(exc)}
                        if batch_reads or independent_reads:
                            raw = call["function"].get("arguments")
                            job.update(
                                tool=call["function"]["name"],
                                arguments=(
                                    raw if isinstance(raw, str) else compact(raw)
                                )[:600],
                            )
                        jobs.append(job)
                batch_name, field = (
                    ("independent_read_batch", "jobs")
                    if mixed
                    else read_batches[next(iter(kinds))]
                )
                return batch_name, {field: jobs}, msg
            if len(calls) > 1 and split_observation and kinds == {split_observation}:
                # Read-only image fields can arrive as separate proposals. Preserve original
                # call IDs and validate the whole record before publishing any observation.
                merged = {}
                if len({c["id"] for c in calls}) != len(calls):
                    raise ValueError("重复调用编号")
                for c in calls:
                    part = json.loads(c["function"]["arguments"])
                    if not isinstance(part, dict) or not part:
                        raise ValueError("观察参数为空或不是对象，未发表")
                    for field, value in part.items():
                        if field in merged:
                            prior = merged[field]
                            # Read-only observations of one attachment may repeat the same
                            # classifications in different words. Keep both witnesses.
                            if (
                                split_observation != "record_mouths"
                                or not all(
                                    isinstance(row, dict)
                                    and set(row) == {"role", "motion", "stable", "why"}
                                    and type(row["stable"]) is bool
                                    and isinstance(row["why"], str)
                                    and row["why"].strip()
                                    for row in (prior, value)
                                )
                                or any(
                                    prior[k] != value[k]
                                    for k in ("role", "motion", "stable")
                                )
                            ):
                                raise ValueError("同一观察项的分类冲突，未发表")
                            value = {
                                **prior,
                                "why": " / ".join(
                                    dict.fromkeys([prior["why"], value["why"]])
                                ),
                            }
                        merged[field] = value
                single = {
                    **calls[0],
                    "function": {**calls[0]["function"], "arguments": compact(merged)},
                }
                name, args = parse_call(
                    {**choice, "message": {**msg, "tool_calls": [single]}}, offered
                )
                if verify:
                    verify(name, args)
                return name, args, msg
            name, args = parse_call(choice, offered)
            if name == "replace_draft_group":
                updated = deepcopy(draft)
                updated["groups"][args["group_number"] - 1] = args["group"]
                name, args = "assemble_on_audio", updated
            if name == "patch_submission":
                updated = deepcopy(draft)
                touched = set()
                for change in args["changes"]:
                    n = change["row"]
                    if n > len(updated["cuts"]) or n in touched:
                        raise ValueError("stale_draft: invalid or duplicate row")
                    updated["cuts"][n - 1].update(
                        {k: v for k, v in change.items() if k != "row"}
                    )
                    touched.add(n)
                name, args = "assemble", updated
            if name == "set_source_start":
                if args["revision"] != revision:
                    raise ValueError(f"stale_draft 当前版本 {revision}")
                changes = []
                for c in args["changes"]:
                    if not 1 <= c["row"] <= len(draft["cuts"]):
                        raise ValueError("草稿刀号越界")
                    row = draft["cuts"][c["row"] - 1]
                    changes.append(
                        {
                            "row": c["row"],
                            "replace_with": [
                                {
                                    **row,
                                    "source": c["source"],
                                    "start": c["start"],
                                    **(
                                        {
                                            "source_end": c["start"]
                                            + row["source_end"]
                                            - row["start"]
                                        }
                                        if "source_end" in row
                                        else {}
                                    ),
                                }
                            ],
                        }
                    )
                args = {"revision": revision, "changes": changes}
                name = "amend_draft"
            if name == "amend_draft":
                args = revise_cuts(draft, args, revision)
                name = "submit_timeline"
            if name in ("submit_timeline", "assemble", "assemble_on_audio"):
                draft = deepcopy(args)
                revision += 1
            if (
                review_target
                and review_schema
                and name in ("record_review", "amend_review")
            ):
                previous = review["report"] if review else {}
                parent = review["revision"] if review else 0
                if name == "amend_review":
                    if not review or args["revision"] != parent:
                        raise ValueError("stale_review: 草稿版本已改变")
                    args = {**previous, **args["changes"]}
                    validate(review_schema["function"]["parameters"], args)
                    name = "record_review"
                changed = [
                    field for field in args if previous.get(field) != args[field]
                ]
                review = {
                    "target": review_target,
                    "revision": parent + bool(changed),
                    "report": deepcopy(args),
                }
                update = {
                    "base": parent,
                    "revision": review["revision"],
                    "changed_fields": changed,
                }
            if verify:
                verify(name, args)
            return name, args, {**msg, "review_update": update} if update else msg
        except (ValueError, KeyError, TypeError, AssertionError) as error:
            retry_without_media = text_only_repairs and (
                isinstance(error, (Rejected, json.JSONDecodeError))
                or str(error).startswith(("stale_draft", "not_offered:"))
                or (
                    str(error).startswith("expected_one_call:")
                    and bool(msg.get("tool_calls"))
                )
            )
            receipt = {
                "executed": False,
                "next_media": "reuse_text_observations"
                if retry_without_media
                else "retain_media",
                "error": str(error),
                "issues": getattr(error, "issues", []),
                "output_limit": next_limit,
                "draft_revision": revision,
                "draft": draft,
                "finish_reason": choice.get("finish_reason"),
            }
            if review:
                receipt["review_draft"] = review
                receipt["review_revision"] = review["revision"]
                if update:
                    receipt["review_update"] = update
            if grow_truncated_output and choice.get("finish_reason") == "length":
                usage = answer.get("usage", {})
                receipt.update(
                    failure_kind="generation_truncated",
                    proposed_calls=len(msg.get("tool_calls") or []),
                    completion_tokens=usage.get("completion_tokens"),
                    reasoning_tokens=(usage.get("completion_tokens_details") or {}).get(
                        "reasoning_tokens"
                    ),
                )
            if rejected_hint and (
                not grow_truncated_output or str(error).startswith("expected_one_call:")
            ):
                hint = rejected_hint(msg)
                if hint:
                    receipt["prerequisite"] = hint
            at_cap = answer.get("usage", {}).get("completion_tokens", 0) >= next_limit
            if grow_truncated_output and (
                choice.get("finish_reason") == "length"
                or (at_cap and isinstance(error, json.JSONDecodeError))
            ):
                receipt["output_truncated"] = True
                next_limit = min(8192, 2 * next_limit)
                receipt["retry_hint"] = (
                    "动作未执行。完整提交一项工具，只填必需参数；可用已有草稿局部修正。"
                )
            save(gateway.root / "ledger" / tag / "rejected.json", receipt)
            history += rejection_messages(msg, receipt)
    raise UnresolvedDraft(receipt, history[-(len(msg.get("tool_calls") or []) + 1) :])
