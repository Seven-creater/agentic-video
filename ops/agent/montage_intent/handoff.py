"""Preserve source evidence, report search provenance and validate candidate drafts."""

from copy import deepcopy
import math
import re
from collections import Counter
from omni_story.agent.tool_contract import Rejected
from omni_story.agent.footage import scene_fields as scene_fields


def reference_record(record):
    record = deepcopy(record)
    people = record.get("cast", [])
    if any("narrative_role" in p for p in people):
        from reference_understanding import check_narrative_cast

        check_narrative_cast(record)
        mapping = {
            p["id"]: (
                p["narrative_role"]
                if p.get("narrative_role") not in (None, "?")
                else p["id"]
            )
            for p in people
        }
        record["observed_cast"] = people
        record["cast"] = [p for p in people if mapping[p["id"]] == p["id"]]
        for s in record["scenes"]:
            s["people"] = list(dict.fromkeys(mapping.get(p, p) for p in s["people"]))
        for t in record.get("turns", []):
            for field in ("speaker", "listener"):
                t[field] = mapping.get(t[field], t[field])
    return {
        k: record[k]
        for k in (
            "story",
            "cast",
            "observed_cast",
            "scenes",
            "turns",
            "checks",
            "review_receipts",
            "unannotated_source_seconds",
            "beats",
            "voice",
            "summary",
        )
        if k in record
    }


def gap_scope(args, reference_scenes=()):
    """Unselected comparisons remain readable, but cannot serve as selected source evidence."""
    selected = {p["id"] for p in args["picks"]}
    active = selected | {k.split(":")[0] for k in selected}
    mentioned = set(re.findall(r"s\d+(?::\d+)?", args["gap"]))
    reference_ids = mentioned & {str(scene["id"]) for scene in reference_scenes}
    return {
        "reference_scene_mentions": sorted(reference_ids),
        "selected_windows": sorted(selected),
        "selected_mentions": sorted(mentioned & active),
        "outside_selection": sorted(mentioned - active - reference_ids),
        "meaning": "未选引用只供回查，不计入已选角色、时长或动作的证据",
    }


def scene_index_row(scene):
    data = scene_fields(scene)
    fields = data["fields"]
    place = str(fields.get("地点", ""))[:22]
    action = str(fields.get("内容") or fields.get("原描述") or scene[1])
    # Sample the beginning and later action. The full scene remains addressable.
    return [
        data["people"],
        place,
        action[:30],
        action[len(action) // 2 : len(action) // 2 + 24],
    ]


def catalogue_pages(scenes, max_bytes=140000):
    import json

    pages, current, size = [], [], 0
    for key in sorted(scenes):
        length = (
            len(
                json.dumps(
                    [key, scene_index_row(scenes[key])], ensure_ascii=False
                ).encode()
            )
            + 2
        )
        if current and size + length > max_bytes:
            pages.append(current)
            current, size = [], 0
        current.append(key)
        size += length
    if current:
        pages.append(current)
    return pages


def retrieve(scenes, query, previous=(), requested=(), limit=30):
    def grams(s):
        return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", s))

    words = grams(query)
    docs = {key: grams(s[1]) for key, s in scenes.items()}
    counts = Counter(t for doc in docs.values() for t in doc)
    matched = []
    for key, doc in docs.items():
        common = words & doc
        if common:
            score = sum(math.log1p(len(docs) / (1 + counts[t])) for t in sorted(common))
            matched.append((score, key, sorted(common)))
    matched.sort(key=lambda v: (-v[0], v[1]))
    return {
        "matches": [{"id": k, "terms": t} for _, k, t in matched[:limit]],
        "match_count": len(matched),
        "previous": list(dict.fromkeys(k for k in previous if k in docs)),
        "requested": list(dict.fromkeys(k for k in requested if k in docs)),
    }


def check_list(obj, options, nmax, names, nmin=1, require_gap=False):
    if not isinstance(obj, dict) or not isinstance(obj.get("picks"), list):
        raise ValueError("picks 须为候选列表")
    rows = obj["picks"]
    errors = []
    seen = set()
    if not nmin <= len(rows) <= nmax:
        errors.append({"field": "picks", "actual": len(rows), "allowed": [nmin, nmax]})
    for index, row in enumerate(rows, 1):
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in options or key in seen:
            errors.append({"row": index, "id": key, "error": "unknown_or_duplicate"})
            continue
        seen.add(key)
        missing = [
            k for k in names if not isinstance(row.get(k), str) or not row[k].strip()
        ]
        if missing:
            errors.append({"row": index, "id": key, "missing": missing})
    if require_gap and (not isinstance(obj.get("gap"), str) or not obj["gap"].strip()):
        errors.append({"missing": ["gap"]})
    if errors:
        raise Rejected(errors)
    return True
