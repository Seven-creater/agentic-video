"""Preserve source evidence, report search provenance and validate candidate drafts."""

import math
import re
from collections import Counter
from omni_story.agent.tool_contract import Rejected
from omni_story.agent.footage import scene_fields as scene_fields


def reference_record(record):
    return {
        k: record[k]
        for k in (
            "story",
            "cast",
            "scenes",
            "turns",
            "checks",
            "review_receipts",
            "beats",
            "voice",
            "summary",
        )
        if k in record
    }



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
