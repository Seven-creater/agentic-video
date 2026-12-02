"""Ground cross-scene casting in stable appearances and independently addressable frames."""

from collections import Counter
from itertools import combinations
import re


def main_groups(reference):
    if not isinstance(reference, dict):
        return {}
    groups = {}
    for scene in reference.get("scenes", []):
        if scene.get("kind") != "main" or scene.get("mode") in ("narration","visual"):
            continue
        people = list(dict.fromkeys(p for p in scene["people"] if p != "?"))
        turns = [t for t in reference.get("turns", []) if t.get("scene") == scene["id"]]
        if scene.get("mode") in ("mixed", "unknown") and not any(t.get("mode") == "dialogue" for t in turns):
            continue
        dialogue = {
            turn.get(key)
            for turn in turns
            if turn.get("mode") not in ("narration", "unknown")
            for key in ("speaker", "listener")
        }
        speaking_pair = [p for p in people if p in dialogue]
        groups[scene["id"]] = speaking_pair if len(speaking_pair) >= 2 else people
    return groups


def casting_groups(reference):
    """Visual scenes can carry a recurring actor without containing any dialogue."""
    groups = main_groups(reference)
    for scene in reference.get("scenes", []):
        people = [p for p in scene.get("people", []) if p != "?"]
        if scene["kind"] == "main" and scene.get("mode") != "narration" and people:
            groups.setdefault(scene["id"], people)
    return groups


def shared_roles(groups):
    roles = Counter(role for group in groups.values() for role in group)
    return [r for r, n in roles.items() if n > 1]


def catalog_pairs(windows):
    counts = Counter()
    for item in windows.values():
        ids = sorted(set(p for p in item["people"] if re.fullmatch(r"C\d+", p)))
        counts.update(combinations(ids, 2))
    return [[a, b, n] for (a, b), n in counts.most_common(36)]


def window_search(windows, actors, query, offset=0, limit=12, bindings=()):
    terms = set(re.findall(r"(?=([\u3400-\u9fff]{2}))", query.lower())) | set(re.findall(r"[a-z0-9_]+", query.lower()))
    known = {actor for item in windows.values() for actor in item["people"]}
    mapping = {
        row["role"]: row["actor_id"]
        for row in bindings
        if row.get("actor_id") in known
        and row["role"] in actors
        and row["role"] not in known
    }
    if mapping:
        resolved = list(dict.fromkeys(mapping.get(actor, actor) for actor in actors))
        result = window_search(windows, resolved, query, offset, limit)
        return {
            **result,
            "requested_actors": actors,
            "bound_catalog_actors": mapping,
            "resolved_actors": resolved,
        }
    unknown = sorted(set(actors)-known)
    if unknown:
        # Keep exact results separate. Alternative windows may be inspected, never auto-selected.
        fallback = window_search(windows,[a for a in actors if a in known],query,offset,limit)
        nearby = sorted({a for hit in fallback["windows"].values() for a in hit["people"]})
        return {"total":None,"actor_match_count":None,"lexical_match_count":None,"page_count":0,"observed_on_page":None,"strict_search_executed":False,"library_exhausted":False,"offset":offset,"windows":{},"status":"unknown_catalog_actor",
                "unmatched":unknown,"available_labels_in_suggestions":nearby,
                "suggested_windows":fallback["windows"],"alternative_total":fallback["total"],
                "hint":"actors 需填库内标签。剧情角色ID不等于目录标签。可点看建议窗、自选上列标签，或清空actors按外观词搜。"}
    rows = []
    wanted = set(actors)
    actor_count = lexical_count = 0
    for k, item in windows.items():
        people = set(item["people"])
        if not wanted <= people:
            continue
        text = " ".join([*people, item["action"], item["speech"]])
        hits = sum(t in text.lower() for t in terms)
        actor_count += 1
        lexical_count += int(bool(hits))
        if not wanted and terms and not hits:
            continue
        # Two specified actors express a pair query. Keep crowd shots reachable lower down.
        pair_only = len(wanted) == 2 and people == wanted
        reciprocal = len(wanted) == 2 and bool(
            re.search(
                r"面对面|面对对方|面向对方|对视|望向|朝向|回应|交谈|互相|相视|轮流",
                item["action"],
            )
        )
        rows.append((pair_only, reciprocal, hits, k))
    rows.sort(key=lambda x: (-int(x[0]), -int(x[1]), -x[2], x[3]))
    return {
        "status": (
            "no_matching_catalog_rows"
            if not rows
            else "actor_only_alternatives"
            if wanted and query.strip() and not lexical_count
            else "catalog_hits"
        ),
        "actor_match_count": actor_count if wanted else None,
        "lexical_match_count": lexical_count if query.strip() else None,
        "page_count": len(rows[offset : offset + limit]),
        "observed_on_page": None,
        "strict_search_executed": True,
        "count_scope": "目录过滤命中数；尚未核实可剪性",
        "total": len(rows),
        "offset": offset,
        "windows": {
            k: {
                "people": windows[k]["people"],
                "action": windows[k]["action"][:130],
                "speech": windows[k]["speech"][:90],
                "frames": windows[k]["frames"],
            }
            for *_, k in rows[offset : offset + limit]
        },
    }


def candidate_access(result, pool, inspect_tool, observed=None):
    """Expose the actual edit prerequisite on the receipt where a candidate is discovered."""
    hits = result.get("windows", {}).keys() | result.get("suggested_windows", {}).keys()
    available = hits.intersection(pool)
    result["observed_on_page"] = len(hits.intersection(observed)) if observed is not None else None
    result["already_available"] = sorted(available)
    result["catalog_only"] = sorted(hits - available)
    if result["catalog_only"]:
        key = result["catalog_only"][0]
        arguments = (
            {"id": key, "why": "填写要核实的关系"}
            if inspect_tool == "inspect_dialogue_window"
            else {"ids": [key]}
        )
        result["inspection_example"] = {
            "tool": inspect_tool,
            "args": arguments,
            "scope": "示例参数，仅在决定使用该候选时取回，可选其他命中",
        }
    return result


def search_memory(events, windows, pool, cuts):
    seen_queries = {}
    used = {c["source"] for c in cuts}
    for event in events:
        receipt = event.get("result", {})
        if event["tool"] == "parallel_search":
            jobs = [
                (q["args"], receipt.get("individual_results", {}).get(q.get("id")))
                for q in event["args"]["queries"] if "args" in q
            ]
        elif event["tool"] == "search_windows":
            jobs = [(event["args"], receipt)]
        else:
            continue
        for q, hits in jobs:
            key = (tuple(q["actors"]), q["query"], q["offset"])
            if not hits or "windows" not in hits:
                if (
                    receipt
                ):  # An executed failure cannot be reinterpreted as a later success.
                    continue
                hits = window_search(windows, q["actors"], q["query"], q["offset"])
            candidates = hits["windows"]
            seen_queries[key] = {
                "query": q,
                "status": hits.get("status"),
                "suggested_windows": list(hits.get("suggested_windows", {}))[:4],
                "total": hits["total"],
                **{k: hits.get(k) for k in ("actor_match_count", "lexical_match_count", "page_count", "observed_on_page")},
                "for_comparison": dict(list(candidates.items())[:4]),
                "now_in_pool": [k for k in candidates if k in pool],
                "actually_cut": [k for k in candidates if k in used],
            }
    return list(seen_queries.values())[-4:]


def parallel_search(windows, queries, bindings=()):
    return {
        "individual_results": {
            q["id"]: {"executed": False, "error": q["error"]} if "error" in q else window_search(
                windows,
                q["args"]["actors"],
                q["args"]["query"],
                q["args"]["offset"],
                bindings=bindings,
            )
            for q in queries
        }
    }


def validate_cast_proof(rows, groups, sampled, selected, partial, allowed=None):
    seen, appearances, identities = {}, {}, {}
    missing = {(scene, role) for scene, roles in groups.items() for role in roles}
    for row in rows:
        scene, role, look, window, frame = (
            row[k] for k in ("scene", "role", "look", "window", "frame")
        )
        if (
            role not in (allowed or groups).get(scene, [])
            or window not in selected
            or frame not in sampled.get(window, [])
        ):
            raise ValueError(f"角色、窗口或实看帧没有依据: {row}")
        if (
            not look.strip()
            or not row["visible"].strip()
            or look.strip() in {"?", "未知"}
        ):
            raise ValueError("未知请记入缺口；实证需写可辨认外观与动作")
        # Some observers append a continuity annotation to the same identity.
        # Retain physical qualifiers (衣着/配饰) that may distinguish different actors.
        identity = re.sub(r"[（(]同一外观[）)]$", "", look.strip()).strip()
        if not identity:
            raise ValueError("需可辨认的演员外观")
        actor_id = row.get("actor_id", "?")
        if actor_id != "?":
            if role in identities and identities[role] != actor_id:
                raise ValueError(
                    f"{role} 的角色证据引用了不同演员 {identities[role]} 与 {actor_id}"
                )
            if any(r != role and code == actor_id for r, code in identities.items()):
                raise ValueError(f"{actor_id} 已用于另一角色，无法区分")
        if (
            role in appearances
            and appearances[role] != identity
            and (actor_id == "?" or identities.get(role) != actor_id)
        ):
            raise ValueError(
                f"{role} 跨场换了外观 {appearances[role]} / {look}。换窗、用相同视觉身份或保留缺口"
            )
        key = (scene, identity)
        if key in seen and seen[key] != role:
            raise ValueError(f"{scene} 中两个不同互动角色使用同一外观")
        seen[key] = role
        appearances.setdefault(role, identity)
        if actor_id != "?":
            identities[role] = actor_id
        missing.discard((scene, role))
    if missing and not partial:
        raise ValueError(f"以下主场人物缺少来源 {sorted(missing)}")
    return {"looks": appearances, "missing": [list(v) for v in sorted(missing)]}


def pool_duration(reference, proof, pool, fps=30):
    """Distinct source frames give an upper bound before checking the useful part of each window."""
    groups = main_groups(reference)
    result = []
    for scene in reference["scenes"]:
        sid = scene["id"]
        if sid not in groups:
            continue
        keys = {v["window"] for v in proof if v["scene"] == sid and v["window"] in pool}
        by_source = {}
        for k in keys:
            row = pool[k]
            start = round(row.get("origin_seconds", 0) * fps)
            by_source.setdefault(row.get("source_sha", k), []).append(
                (start, start + row["frames"])
            )
        available = 0
        for ranges in by_source.values():
            end = -1
            for a, b in sorted(ranges):
                available += max(0, b - max(a, end))
                end = max(end, b)
        wanted = round(scene["b"] * fps) - round(scene["a"] * fps)
        result.append(
            {
                "scene": sid,
                "scene_frames": wanted,
                "witnessed_windows": sorted(keys),
                "maximum_distinct_frames_in_witnessed_windows": available,
                "shortfall_without_reuse_or_other_windows": max(0, wanted - available),
            }
        )
    return result


def timeline_coverage(reference, proof, cuts, fps=30):
    """Source evidence is an anchor, not a claim about every frame in the window."""
    groups = casting_groups(reference)
    scenes = [s for s in reference["scenes"] if s["id"] in groups]
    result = []
    for s in scenes:
        a, b = round(s["a"] * fps), round(s["b"] * fps)
        needed = set(groups[s["id"]])
        pos = 0
        sources = set()
        anchored = set()
        neighboring_anchors = []
        for cut in cuts:
            left, right = max(a, pos), min(b, pos + cut["frames"])
            if left < right:
                sources.add(cut["source"])
                lo, hi = cut["start"] + left - pos, cut["start"] + right - pos
                for mark in proof:
                    if mark["window"] != cut["source"] or not lo <= mark["frame"] < hi:
                        continue
                    if mark["scene"] == s["id"]:
                        anchored.add(mark["role"])
                    else:
                        neighboring_anchors.append(
                            {
                                "intended_scene": mark["scene"],
                                "output_frame": left + mark["frame"] - lo,
                                "source": mark["window"],
                                "source_frame": mark["frame"],
                                "seen": mark.get("visible", ""),
                            }
                        )
            pos += cut["frames"]
        result.append(
            {
                "scene": s["id"],
                "out": [a, b],
                "sources": sorted(sources),
                "other_scene_anchors_used_here": neighboring_anchors,
                "roles_without_exact_anchor": sorted(needed - anchored),
            }
        )
    return result
