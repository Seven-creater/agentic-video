"""Evidence for repairing a dialogue cut. Source timestamps, rather than shot labels, identify replays."""

import re
from fractions import Fraction


def recover_samples(existing, raw, legend):
    """Restore sampled frames lost because a vision response used named fields."""
    values = raw.get("rows", []) if isinstance(raw, dict) else raw
    if (
        isinstance(values, list)
        and len(values) == 1
        and isinstance(values[0], dict)
        and "rows" in values[0]
    ):
        values = values[0]["rows"]
    recovered = {v["t"]: dict(v) for v in existing}
    for row in values if isinstance(values, list) else []:
        if isinstance(row, dict):
            t = row.get("frame")
            ids = row.get("identity")
            action = row.get("action")
        elif isinstance(row, list) and len(row) >= 3:
            t, ids, action = row[:3]
        else:
            continue
        try:
            t = int(t)
        except (TypeError, ValueError):
            continue
        if t not in recovered or recovered[t]["ids"] or not isinstance(action, str):
            continue
        tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_]*", str(ids)))
        cast = [k for k in legend if k in tokens]
        if cast:
            recovered[t] = {"t": t, "ids": cast, "action": action}
    return [recovered[k] for k in sorted(recovered)]


def visible_run(rows, participants, step=15):
    longest = run = 0
    previous = None
    for row in sorted(rows, key=lambda x: x["t"]):
        if set(row["ids"]) == set(participants):
            run = (
                run + row["t"] - previous
                if previous is not None and row["t"] - previous <= step
                else 0
            )
            previous = row["t"]
            longest = max(longest, run)
        else:
            previous = None
    return longest


def trace(cuts, pool, maps, reusable=()):
    """Count each repeated output frame once, including overlapping windows with different IDs."""
    history = {}
    output = 0
    rows = []
    for index, cut in enumerate(cuts):
        shot, offset, n = cut["shot"], cut["offset"], cut["frames"]
        if offset < 0 or n <= 0 or offset + n > len(maps[shot]["pts"]):
            raise ValueError(f"Invalid playable range for {shot}")
        sha = pool[shot]["source_sha"]
        tb = Fraction(maps[shot]["time_base"])
        seen, previous, allowed = 0, set(), 0
        for relative, pts in enumerate(maps[shot]["pts"][offset : offset + n], offset):
            key = (sha, pts * tb)
            if key in history:
                seen += 1
                previous.add(history[key])
                # A stable reply can recur after a cutaway. Adjacent repeated frames still need a new in-point.
                if history[key] != index - 1 and any(
                    s == shot and a <= relative < b for s, a, b in reusable
                ):
                    allowed += 1
            history[key] = index
        rows.append(
            {
                "cut": index + 1,
                "output": [output, output + n],
                "shot": shot,
                "offset": offset,
                "repeated": seen,
                "reusable": allowed,
                "unapproved": seen - allowed,
                "earlier_cuts": sorted(v + 1 for v in previous),
            }
        )
        output += n
    return rows


def performance_options(spans, pool, maps, phase, people, cues, prefix, limit=8):
    """Build executable alternatives at turn boundaries or on a regular frame grid.

    A cut may carry multiple turns. Candidate identities are measured in the original
    file's clock so overlapping catalog windows do not evade the replay check.
    """
    a, b = phase["start"], phase["end"]
    duration = b - a
    participants = set(people)
    turns = {c["a"] - a for c in cues if a < c["a"] < b}
    clocks = sorted({0, duration, *turns, *range(30, duration, 30)})
    anchor_length = min(24, duration)
    compatible = [
        s
        for s in spans
        if set(s["ids"]) and set(s["ids"]) <= participants and s["kind"] != "other"
    ]
    if not compatible or len(participants) == 1:
        compatible += [
            s for s in spans if s not in compatible and set(s["ids"]) & participants
        ]
    ticks = {
        k: [(pool[k]["source_sha"], v * Fraction(m["time_base"])) for v in m["pts"]]
        for k, m in maps.items()
    }

    def seen(c):
        return frozenset(ticks[c["shot"]][c["offset"] : c["offset"] + c["frames"]])

    previous_set = frozenset().union(*(seen(c) for c in prefix))
    last = prefix[-1] if prefix else None
    # score, cuts with visual evidence, all played frames, preceding cut, exchange established
    bank = {0: [(0, [], previous_set, last, len(participants) < 2)]}

    def diverse(states, n):
        kept = []
        counts = {}
        used = set()
        for s in sorted(states, key=lambda x: -x[0]):
            sequence = tuple((c["shot"], c["offset"], c["frames"]) for c in s[1])
            signature = (sequence[0][0], sequence[-1][0], s[4]) if sequence else ()
            if sequence in used or counts.get(signature, 0) >= 3:
                continue
            counts[signature] = counts.get(signature, 0) + 1
            used.add(sequence)
            kept.append(s)
            if len(kept) >= n:
                break
        return kept

    for t in clocks[:-1]:
        states = diverse(bank.pop(t, []), 12)
        for end in (e for e in clocks if e > t):
            n = end - t
            if n < min(14, duration):
                continue
            next_states = []
            for s in compatible:
                if s["b"] - s["a"] < n:
                    continue
                ids = set(s["ids"])
                pair = (
                    s["kind"] == "exchange"
                    and ids == participants
                    and n >= anchor_length
                )
                for off in {s["a"], (s["a"] + s["b"] - n) // 2, s["b"] - n}:
                    cut = {"shot": s["shot"], "offset": off, "frames": n}
                    source = seen(cut)
                    for old_score, old, played, last, established in states:
                        if not established and not pair and end > min(duration / 2, 60):
                            continue
                        if (
                            old
                            and last["shot"] == cut["shot"]
                            and off < last["offset"] + last["frames"]
                        ):
                            continue
                        repeat = len(played & source)
                        if repeat and (
                            s["kind"] != "stable_close" or last and source & seen(last)
                        ):
                            continue
                        # Prefer an exchange followed by the right speaker/listener. Leave long holds possible.
                        role_score = 1 if ids <= participants else -0.5
                        strength = role_score + (
                            0.40 if pair and not established else 0.06 if pair else 0
                        )
                        visual_change = 0
                        if last:
                            if last["shot"].split(":")[0] != cut["shot"].split(":")[0]:
                                visual_change -= 16
                            if (
                                last["shot"] == cut["shot"]
                                and last["offset"] + last["frames"] != off
                            ):
                                visual_change -= 16
                        score = (
                            old_score
                            + n * strength
                            - 13
                            + visual_change
                            + (5 if t in turns else 0)
                            - repeat * 0.3
                        )
                        if s["kind"] == "other":
                            score -= 0.75 * n
                        details = dict(
                            **cut, ids=s["ids"], kind=s["kind"], evidence=s["evidence"]
                        )
                        next_states.append(
                            (
                                score,
                                old + [details],
                                played | source,
                                cut,
                                established or pair,
                            )
                        )
            if next_states:
                bank[end] = diverse(bank.get(end, []) + next_states, 18)
    valid = [s for s in bank.get(duration, []) if s[4]]
    return [s[1] for s in diverse(valid, limit)]


def disjoint_windows(first, again, frames, fps=30):
    """Two disjoint unlooped observation windows, so the comparison cannot introduce a repeat."""
    t, u = sorted(
        (
            max(0, min(frames - 1, round(first * fps))),
            max(0, min(frames - 1, round(again * fps))),
        )
    )
    if t == u:
        return []
    mid = (t + u + 1) // 2
    return [
        (max(0, t - fps // 2), min(mid, t + fps)),
        (max(mid, u - fps // 2), min(frames, u + fps)),
    ]


def cited_shots(explanation, selected, catalog):
    """Identify catalog IDs named in a rationale but absent from the selected plan."""
    chosen = {cut["shot"] for cut in selected}
    named = {
        k
        for k in catalog
        if re.search(
            r"(?<![\w:])" + re.escape(k) + r"(?![0-9:])", explanation, flags=re.ASCII
        )
    }
    return {
        "selected": sorted(chosen),
        "mentioned": sorted(named),
        "mentioned_but_unused": sorted(named - chosen),
    }
