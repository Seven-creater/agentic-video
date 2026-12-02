"""Commit a handoff with evidence and let GLM see and confirm or revise its receipt."""

import argparse
from task_context import experience_packet, decision_experience, shown_refs
from action_io import fn, native_action, compact, run_lock
from omni_story.agent.tool_contract import call_receipts
from handoff import gap_scope, check_list
from run import root, gateway, read, save, brief, catalog


def one(film, group):
    with run_lock(root / film / group):
        return select(film, group)


def select(film, group):
    folder = root / film / group
    from cast_continuity import casting_groups

    draft_file = folder / "windows.json"
    empty_slate = draft_file.is_file() and not read(draft_file)["picks"]
    if group != "A" and (any(casting_groups(brief(film)).values()) or empty_slate):
        from visual_cast import choose

        gateway.set_budget("ensemble-", 26, 200000)
        return choose(gateway, root, film, group, brief(film), catalog)
    if empty_slate:
        result = {
            **read(draft_file),
            "confirmed": False,
            "status": "incomplete_selection",
        }
        save(folder / "native-windows.json", result)
        return result
    allowed = read(folder / "offered.json")
    row = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "enum": allowed},
            "use": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": ["id", "use", "evidence"],
        "additionalProperties": False,
    }
    submit = fn(
        "commit_windows",
        "暂存素材组合、用途、依据与缺口",
        {"picks": {"type": "array", "items": row}, "gap": {"type": "string"}},
    )
    stop = fn(
        "confirm_handoff",
        "确认当前组合进入剪辑并保留余下缺口",
        {"reason": {"type": "string", "minLength": 1}},
    )
    opts = {
        k: {
            n: catalog["windows"][k][n]
            for n in ("people", "action", "speech", "frames")
        }
        for k in allowed
    }
    provisional = folder / "windows.json"
    if provisional.exists():
        prior = read(provisional)
    else:
        drafts = sorted(
            (root / "ledger").glob(f"handoff-{film}-{group}-windows*/rejected.json")
        )
        prior = read(drafts[-1]) if drafts else None
    experience = decision_experience(
        experience_packet(
            "scene", brief(film), {k: catalog["windows"][k] for k in allowed}
        ),
        [submit, stop],
    )
    msg = (
        "根据参考、上轮选材草稿和目录选择1至4个可组合的窗口。首次 commit_windows 只暂存。暂存后若愿意把这一组交给剪辑，请调用 confirm_handoff，可带着缺口确认。只有确实要改时再 commit_windows。"
        + compact(
            {
                "reference": brief(film),
                "experience": experience,
                "scene_plan": read(folder / "scenes.json"),
                "previous_proposal": prior,
                "windows": opts,
            }
        )
    )
    journal = folder / "native-events.json"
    events = read(journal) if journal.exists() else []
    history = []
    draft = None
    if events:
        last = events[-1]
        if last["tool"] == "confirm_handoff":
            save(folder / "native-windows.json", last["result"])
            return last["result"]
        history = call_receipts(last["call"], last["result"])
        draft = last["result"]["draft"]
    for i in range(len(events), 4):

        def verify(name, args):
            if name == "commit_windows":
                check_list(args, allowed, 4, ["use", "evidence"], require_gap=True)

        name, args, call = native_action(
            gateway,
            f"handoff-{film}-{group}-commit{i}",
            msg,
            [submit, stop] if draft else [submit],
            verify,
            history=history,
        )
        if name == "confirm_handoff":
            result = {**draft, "confirmed": True, "reason": args["reason"]}
            if experience:
                result.update(shown_experience=shown_refs(experience), cited_experience=args.get("experience_refs", []))
            events.append({"tool": name, "args": args, "call": call, "result": result})
            save(journal, events)
            save(folder / "native-windows.json", result)
            return result
        old_ids = [v["id"] for v in (draft or {}).get("picks", [])]
        draft = {**args, "gap_scope": gap_scope(args, brief(film)["scenes"]), "confirmed": False}
        save(folder / "native-draft.json", draft)
        receipt = {
            "executed": True,
            "draft": draft,
            "same_windows": old_ids == [v["id"] for v in args["picks"]],
            "scope": "仅暂存，尚未交给剪辑。满意可 confirm_handoff；想换窗口或补证可 commit_windows。",
            "decisions_left": 3 - i,
        }
        if experience:
            receipt.update(shown_experience=shown_refs(experience), cited_experience=args.get("experience_refs", []))
        events.append({"tool": name, "args": args, "call": call, "result": receipt})
        save(journal, events)
        history = call_receipts(call, receipt)
    save(
        folder / "native-windows.json",
        {**draft, "confirmed": False, "status": "decision_budget"},
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("film")
    cli.add_argument("group")
    a = cli.parse_args()
    one(a.film, a.group)
