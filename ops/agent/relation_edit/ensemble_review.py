"""Compare visible interaction partners across a single rendered version."""

import hashlib
import re
from action_io import compact
from dialogue_loop import board, indexed_frames
from media_tools import sha, save, proxy
from cast_continuity import main_groups, shared_roles


def compatible_cast(groups, observed):
    # A different reference participant needs a distinguishable principal performer.
    roles = sorted({r for roles in groups.values() for r in roles})
    options = {
        r: set.intersection(
            *(set(observed.get(s, ())) for s, v in groups.items() if r in v)
        )
        for r in roles
    }
    assigned = {}

    def visit(rest):
        if not rest:
            return dict(assigned)
        r = rest[0]
        for actor in sorted(options[r] - set(assigned.values())):
            assigned[r] = actor
            solution = visit(rest[1:])
            if solution is not None:
                return solution
            del assigned[r]
        return None

    return visit(sorted(roles, key=lambda r: len(options[r])))


def scene_rows(rows, slots):
    """Combine an unambiguous per-frame response without inventing partners or times."""
    if len(rows) == len(slots) and {r["id"] for r in rows} == set(slots):
        return rows
    frames = {f"{key}_{n}": (key, n) for key, ns in slots.items() for n in ns}
    merged = {}
    for row in rows:
        key, n = frames.get(row["id"], (None, None))
        if (
            key is None
            or not row.get("interaction")
            or not isinstance(row.get("partners"), list)
            or any(p.get("frame") != n for p in row["partners"])
        ):
            raise ValueError(f"每段一项，段编号为 {list(slots)}")
        current = merged.setdefault(key, {"id": key, "partners": [], "interaction": []})
        for p in row["partners"]:
            if p["look"] not in [x["look"] for x in current["partners"]]:
                current["partners"].append(p)
        current["interaction"].append(row["interaction"])
        if "exchanges" in row:
            current.setdefault("exchanges", []).extend(row["exchanges"])
    if set(merged) != set(slots):
        raise ValueError(f"缺少段编号 {set(slots) - set(merged)}")
    return list(merged.values())


def review_cast(folder, version, reference, cuts_total, ask, motion=False, cast=None):
    scenes = [s for s in reference["scenes"] if s["kind"] == "main"]
    film = folder / f"v{version}.mp4"
    slots = {}
    for s in scenes:
        a = max(0, min(cuts_total - 1, round(s["a"] * 30)))
        b = max(a + 1, min(cuts_total, round(s["b"] * 30)))
        slots[s["id"]] = sorted(set(a + round((b - a - 1) * i / 8) for i in range(9)))
    sheet = folder / f"v{version}-relations.jpg"
    cells = []
    for scene, indices in slots.items():
        cells.extend(
            (pic, f"{scene} out {n}")
            for n, pic in zip(indices, indexed_frames(film, indices))
        )
    board(cells, sheet, 3)
    msg = (
        "静音观察同一条试剪中各段的主要交谈者。先根据实帧描述外观，写每段谁在和谁互动。"
        "同一外观跨段沿用相同的简短名称。只记能看清的交谈者，旁人/路人/插画请排除。每人附该段图上一个实帧号。不确定可留空。"
        '返回 {"scenes":[{"id":"该段ID","partners":[{"look":"稳定外观名","frame":实帧号}],"interaction":"对视/交谈的依据或不明"}]}。各段及图的编号顺序：'
        + compact(slots)
        + f"只需 {len(slots)} 个段结论，每段一项，每个主要外观举一个画面证据。"
    )

    cast_ids = {r["role"] for r in (cast or [])}
    if cast_ids:
        labels = {r["role"]: re.sub(r"C\d+", "", r["actor"]).strip() for r in cast}
        msg = (
            "只看实帧，每段各写一条记录。描述全片实际互动，原片台词和应有角色关系未提供。"
            "人物编号到可见外观 "
            + compact(labels)
            + "。画面帧号 "
            + compact(slots)
            + '。JSON 格式 {"scenes":[{"id":"实际段ID","partners":[{"look":"看见的外观","frame":证据帧}],'
            '"exchanges":[{"pair":["人物编号","另一编号"],"frames":[证据帧],"evidence":"实际两人互相回应、对视或正反打的视觉依据"}],'
            '"interaction":"谁在和谁互动，或无法认出"}]}。不同画面先后出现、群演围观、独自看书都不能单独证明两人交谈。'
            "看不出互动时 exchanges 留空。有运动视频时结合运动，但举证列图上的帧。每段一项。"
        )

    def validate(v):
        rows = scene_rows(v.get("scenes", []), slots)
        if len(rows) != len(slots) or {r["id"] for r in rows} != set(slots):
            raise ValueError("请逐段列出所有段ID")
        for row in rows:
            if not isinstance(row.get("partners"), list) or not row.get("interaction"):
                raise ValueError("需要交谈者数组和互动证据")
            for actor in row["partners"]:
                if (
                    not actor["look"].strip()
                    or type(actor["frame"]) != int
                    or actor["frame"] not in slots[row["id"]]
                ):
                    raise ValueError(f"证据请使用该段真实采样帧 {slots[row['id']]}")
            if cast_ids:
                if not isinstance(row.get("exchanges"), list):
                    raise ValueError("每段填写 exchanges 数组，看不清给 []")
                for exchange in row["exchanges"]:
                    pair = exchange.get("pair", [])
                    frames = exchange.get("frames", [])
                    if (
                        len(set(pair)) != 2
                        or len(pair) != 2
                        or set(pair) - cast_ids
                        or not frames
                        or any(
                            type(n) != int or n not in slots[row["id"]] for n in frames
                        )
                        or not exchange.get("evidence")
                    ):
                        raise ValueError(
                            f"互动需两位不同的演员编号 {sorted(cast_ids)}、图上依据帧与所见动作；未知可留空"
                        )
        return True

    media = [sheet]
    if motion:
        silent = folder / f"v{version}-silent-relations.mp4"
        proxy(film, silent, silent=True)
        media.insert(0, silent)
    visual = ask(
        f"ensemble-v{version}"
        + (
            "-edges-" + hashlib.sha256(compact(cast).encode()).hexdigest()[:12]
            if cast_ids
            else ""
        )
        + ("-motion" if motion else ""),
        msg,
        media,
        limit=1400,
        validate=validate,
    )
    visual["scenes"] = scene_rows(visual["scenes"], slots)
    groups = main_groups(reference)
    observed = {
        r["id"]: [
            a["look"] for a in r["partners"] if a["look"] not in ("未知", "?", "不明")
        ]
        for r in visual["scenes"]
    }
    mapping = None if cast_ids else compatible_cast(groups, observed)
    missing_by_scene = {}
    if cast_ids:
        for row in visual["scenes"]:
            expected = set(groups[row["id"]])
            edges = [set(e["pair"]) for e in row["exchanges"]]
            supported = set().union(*(pair for pair in edges if pair <= expected))
            missing_by_scene[row["id"]] = (
                sorted(expected - supported) if len(expected) > 1 else []
            )
    result = {
        "verified_against_declared_cast": bool(cast_ids),
        "missing_declared_roles": missing_by_scene,
        "version": version,
        "motion": motion,
        "film_sha": sha(film),
        "sheet_sha": sha(sheet),
        "sampled": slots,
        "observed": visual["scenes"],
        "reference_groups": groups,
        "shared_reference_roles": shared_roles(groups),
        "feasible_from_visible_pairs": not any(missing_by_scene.values())
        if cast_ids
        else mapping is not None,
        **({"appearance_only_assignment": mapping} if not cast_ids else {}),
        "meaning": "按当前成片可辨外观检查两段关系。若不成立，先区分池中有别的可组合镜头还是需全库找同演员，改入点可能只能修口型。",
    }
    save(folder / f"v{version}-relations.json", result)
    return result
