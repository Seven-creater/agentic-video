"""Reopen the library from an actual dialogue gap when the experiment permits search."""

from pathlib import Path

from action_io import fn, search_gap_fields
from media_tools import read, save, sha
from speaker_focus import focus_read, bind_observations
from speech_evidence import scan_window


def tools_for_search(hits):
    search = fn(
        "search_windows",
        "按目标演员的目录标签和当前画面的缺口搜全库。只需要外观时可用关键词。",
        {
            "actors": {"type": "array", "items": {"type": "string"}},
            **search_gap_fields(),
            "query": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
        },
    )
    if not hits:
        return [search]
    add = fn(
        "inspect_dialogue_window",
        "取回一个搜索命中，核实全幅说者和可用嘴部区间。",
        {
            "id": {"type": "string", "enum": sorted(hits)},
            "why": {"type": "string", "minLength": 1},
        },
    )
    return [search, add]


def incorporate(info, pool, observed, slots, looks):
    pool[info["id"]] = info["asset"]
    observed[info["id"]] = info["observation"]
    slots.update(info["slots"])
    looks.update(info["looks"])


def inspect_hit(gateway, evidence, key, actors):
    from assets import load_assets

    dest = evidence / "library" / key.replace(":", "_")
    dest.mkdir(parents=True, exist_ok=True)
    file = dest / "verified.json"
    if file.exists():
        info = read(file)
        if sha(Path(info["asset"]["path"])) != info["asset_sha"]:
            raise ValueError("补搜源窗指纹改变")
        bind_observations(info["looks"], actors)
        return info
    asset = load_assets([key])[key]
    view = scan_window(key, asset, dest, actors, gateway)
    slots = {
        f"{key}-{i}": dict(s, loopable=s["stable"])
        for i, s in enumerate(view["slots"], 1)
    }
    looks = focus_read(gateway, dest, slots, {key: asset}, actors)
    info = {
        "id": key,
        "asset": asset,
        "asset_sha": sha(Path(asset["path"])),
        "observation": view,
        "slots": slots,
        "looks": looks,
    }
    save(file, info)
    return info
