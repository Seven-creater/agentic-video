"""Coverage concerns the supplied media, not hidden provider sampling."""

import re


def identified(value):
    if not isinstance(value, str) or not value.strip():
        return False
    if value.strip().lower() in {"?", "？", "-", "n/a", "none", "不明", "不详", "不清楚"}:
        return False
    return not re.match(
        r"^(?:未知|未判定|无法确定|无法辨认|无法判断|不确定|看不清|听不清|unknown|uncertain)(?:$|[，。,.：:、\s]|谁)",
        value.strip(),
        re.I,
    )


def missing_ranges(rows, duration, silent=False):
    end = 0.0
    gaps = []
    for row in sorted(rows, key=lambda v: v["start"]):
        if row.get("status") != "observed" or row.get("silent") is not silent:
            continue
        if row["start"] > end + 1e-5:
            gaps.append([end, row["start"]])
        end = max(end, row["end"])
    if end < duration - 1e-5:
        gaps.append([end, duration])
    return gaps
