"""Compare unprompted heard turns with the locked script after the reviewer has answered."""

import re
from collections import Counter
from difflib import SequenceMatcher


def words(text):
    return "".join(c.casefold() for c in text if c.isalnum())


def clauses(text):
    return [item for item in re.split(r"[。！？!?；;]+", text) if words(item)]


def blocks(cues, width=4):
    """Overlap a turn so a reply at a boundary is seen with its preceding question."""
    groups = []
    for start in range(0, len(cues), width - 1):
        group = cues[start : start + width]
        if len(group) == 1 and groups:
            break
        groups.append(group)
    return groups


def attribute(cues, turns, actors):
    expected = [
        (c["id"], idx, actors[c["role"]], clause)
        for c in cues
        for idx, clause in enumerate(clauses(c["text"]))
    ]
    heard, labels = "", []
    for row in turns:
        value = words(row["heard"])
        heard += value
        labels.extend([row["who"]] * len(value))
    ref = "".join(words(v) for _, _, _, v in expected)
    matched = {}
    for a, b, size in SequenceMatcher(
        None, ref, heard, autojunk=False
    ).get_matching_blocks():
        matched.update((a + k, labels[b + k]) for k in range(size))
    cursor = 0
    result = []
    for line, index, target, clause in expected:
        n = len(words(clause))
        evidence = Counter(
            matched[i] for i in range(cursor, cursor + n) if i in matched
        )
        count = sum(evidence.values())
        verdict = "unclear"
        if count >= max(1, (n * 3 + 4) // 5):
            if set(evidence) == {target}:
                verdict = "pass"
            elif any(actor not in (target, "?") for actor in evidence):
                verdict = "wrong"
        result.append(
            dict(
                line=line,
                index=index,
                clause=clause,
                expected=target,
                heard_votes=dict(evidence),
                matched=count,
                length=n,
                status=verdict,
            )
        )
        cursor += n
    return result


def combine(reviews):
    by_clause = {}
    for review in reviews:
        for row in review:
            by_clause.setdefault((row["line"], row["index"]), []).append(row)
    rows = []
    for group in by_clause.values():
        votes = Counter(row["status"] for row in group)
        status = (
            "pass"
            if votes["pass"] == len(group)
            else ("wrong" if votes["wrong"] else "unclear")
        )
        rows.append(
            dict(
                line=group[0]["line"],
                index=group[0]["index"],
                clause=group[0]["clause"],
                status=status,
                observations=group,
            )
        )
    return rows
