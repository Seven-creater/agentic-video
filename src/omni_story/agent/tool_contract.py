"""Validate precisely the schema that was advertised to the model."""

import json

from jsonschema import Draft202012Validator


class Rejected(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__(json.dumps(issues, ensure_ascii=False))


def validate(schema, arguments):
    issues = []
    for error in Draft202012Validator(schema).iter_errors(arguments):
        issues.append(
            {
                "path": list(error.absolute_path),
                "rule": error.validator,
                "message": error.message[:350],
            }
        )
    if issues:
        raise Rejected(issues)


def call_receipts(message, receipt):
    """A native response must answer each offered call ID, including rejected batches."""
    calls = message.get("tool_calls") or []
    if not calls:
        return []
    assistant = {
        "role": "assistant",
        "content": message.get("content"),
        "tool_calls": calls,
    }
    individual = (
        receipt.get("individual_results") if isinstance(receipt, dict) else None
    )
    replies = [
        {
            "role": "tool",
            "tool_call_id": call["id"],
            "content": json.dumps(
                individual.get(
                    call["id"],
                    {"executed": False, "error": "missing_individual_receipt"},
                )
                if isinstance(individual, dict)
                else receipt,
                ensure_ascii=False,
            ),
        }
        for call in calls
    ]
    return [assistant, *replies]


def parse_call(choice, schemas):
    if choice.get("finish_reason") == "length":
        raise ValueError("output_truncated: 工具输出被截断，未执行")
    calls = choice["message"].get("tool_calls") or []
    if len(calls) != 1:
        raise ValueError("expected_one_call: 需要一个可执行动作")
    function = calls[0]["function"]
    offered = {s["function"]["name"]: s["function"]["parameters"] for s in schemas}
    name = function["name"]
    if name not in offered:
        raise ValueError(f"not_offered: {name}；本轮可用 {list(offered)}")
    args = json.loads(function["arguments"])
    validate(offered[name], args)
    return name, args


def parse_record(choice):
    value = choice["message"].get("content") or ""
    if choice.get("finish_reason") == "length":
        raise ValueError("output_truncated: 超出输出长度。请压缩说明并保留必要参数。")
    if not value.strip():
        raise ValueError("empty_output: 未收到可执行参数")
    return json.loads(value.strip().removeprefix("```json").removesuffix("```").strip())
