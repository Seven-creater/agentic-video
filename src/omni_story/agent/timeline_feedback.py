"""Optional observations for a model-driven timeline. Neither function chooses an action."""


def source_overlaps(timeline, origins):
    """Project overlapping original-frame ranges into both output placements.

    Each origin piece is (window offset, length, source id, original start).
    Disjoint parts of the same edited window may point to different originals.
    """
    placements = []
    at = 0
    for shot_index, cut in enumerate(timeline):
        start, length = cut["start"], cut["frames"]
        for local, count, source, origin in origins[cut["source"]]:
            lo, hi = max(start, local), min(start + length, local + count)
            if lo < hi:
                placements.append(
                    (
                        shot_index,
                        source,
                        origin + lo - local,
                        origin + hi - local,
                        at + lo - start,
                    )
                )
        at += length
    overlaps = []
    for i, (idx, source, a, b, output) in enumerate(placements):
        for idx2, src2, c, d, out2 in placements[i + 1 :]:
            lo, hi = max(a, c), min(b, d)
            if source == src2 and lo < hi:
                overlaps.append(
                    {
                        "shots": [idx + 1, idx2 + 1],
                        "first": [output + lo - a, output + hi - a],
                        "second": [out2 + lo - c, out2 + hi - c],
                    }
                )
    return overlaps


def review_evidence(timeline, origins, fps):
    return {
        "fps": fps,
        "interval": "成片帧左闭右开",
        "same_source_frames": source_overlaps(timeline, origins),
        "interpretation": "共享原始帧仅说明画面取用重叠，可含反应近景复用。分别记录看见、有疑问和不可见的证据；不能凭目标填人物。",
    }


def stopping_feedback(timeline, watches, events, remaining, unseen):
    last = events[-1] if events else {}
    return {
        "remaining_actions_including_this": remaining,
        "new_library_items_available": unseen,
        "observations_of_current_cut": sum(rows == timeline for rows in watches),
        "last_action": last.get("tool"),
        "last_new_candidates": len(last.get("added", [])),
        "last_changed_picture_plan": last.get("changed", False),
        "last_new_visual_observation": last.get("fresh_watch", False),
        "question": "结合现有证据判断还有哪个具体缺口、下一步能取得什么新信息。当前可交付或预算内无法完成时均可主动结束，由你决定。",
    }
