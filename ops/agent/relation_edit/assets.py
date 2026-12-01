from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os, subprocess as sp, shutil
from media_tools import read, save, ff, inspect
from dialogue_loop import board, indexed_frames
from start import r, lib, ask

asdir = r / "assets"
asdir.mkdir(exist_ok=True)


def tag(k):
    return k.replace(":", "_")


cache = {}
for legacy in (
    Path(x) for x in os.environ.get("EDIT_ASSET_CACHES", "").split(os.pathsep) if x
):
    for id, v in read(legacy / "pool-map.json").items():
        p = legacy / "pool" / (id + ".mp4")
        if p.is_file() and (legacy / "pool" / (id + ".done")).exists():
            cache[(v["window"], v["source_sha"], v["start"], v["frames"])] = p


def load_assets(keys):
    keys = sorted(set(keys))
    new = []
    for k in keys:
        row = lib["windows"][k]
        f = asdir / (tag(k) + ".mp4")
        if f.is_file():
            continue
        cached = cache.get((k, row["source_sha"], row["start"], row["frames"]))
        if cached:
            shutil.copyfile(cached, f)
        else:
            new.append(k)
    if new:
        batch = r / ("batch-" + tag(new[0]) + "-" + str(len(new)))
        batch.mkdir(exist_ok=True)
        items = {tag(k): lib["windows"][k] | {"window": k} for k in new}
        save(batch / "pool-map.json", items)
        sp.run(
            [os.sys.executable, Path(__file__).with_name("fetch_clean.py"), batch],
            check=True,
        )
        for k in new:
            shutil.copyfile(
                batch / "pool" / (tag(k) + ".mp4"), asdir / (tag(k) + ".mp4")
            )
    for k in keys:
        assert (
            int(inspect(asdir / (tag(k) + ".mp4"))[0]["nb_frames"])
            == lib["windows"][k]["frames"]
        ), k
    return {
        k: {
            "path": str(asdir / (tag(k) + ".mp4")),
            "frames": lib["windows"][k]["frames"],
        }
        for k in keys
    }


def source_note(k, caller):
    s = lib["windows"][k]
    view = asdir / (tag(k) + "-proxy.mp4")
    dest = asdir / (tag(k) + ".json")
    if dest.exists():
        return read(dest)
    ff(
        "-i",
        asdir / (tag(k) + ".mp4"),
        "-vf",
        "fps=8,scale=640:360",
        "-an",
        "-threads",
        2,
        view,
    )

    def valid(d):
        if not d.get("visible") or not isinstance(d.get("events"), list):
            raise ValueError("需 visible 及 events；不确定的动作可留空")
        for event in d["events"]:
            a, b = event["out"]
            if (
                type(a) != int
                or type(b) != int
                or not 0 <= a < b <= s["frames"]
                or not event.get("seen")
            ):
                raise ValueError(f"动作区间须用本源窗的帧 [0,{s['frames']}) 及实见动作")
        return True

    msg = f"仅看这一个无声素材窗口，共{s['frames']}帧，30fps。按明显变化写谁和谁同框、谁转向谁、开口和道具动作、有无不确定。包含开头和末尾，说明粗略时间。JSON 含简短 visible，以及 events 数组，每项 out=[源起帧,止帧不含]、seen=可见演员和动作。区分起步、停住及持续说话；无证据可空。"
    val = caller(
        "src-" + tag(k),
        msg,
        [view],
        limit=1250,
        validate=valid,
    )
    save(dest, val)
    return val


def recently_added_frames(folder, events, pool):
    # Recovered sessions can rebuild the contact sheet from the persisted pool.
    latest = next(
        (
            event["result"].get("available")
            for event in reversed(events)
            if event["tool"] == "add_windows" and event["result"].get("available")
        ),
        [],
    )
    if not latest:
        return [], {}
    folder.mkdir(parents=True, exist_ok=True)
    keys = {
        k: sorted({round(i * (pool[k]["frames"] - 1) / 4) for i in range(5)})
        for k in latest
    }
    dest = folder / ("-".join(tag(k) for k in latest) + ".jpg")
    if not dest.is_file():
        cells = []
        for k, frames in keys.items():
            images = indexed_frames(Path(pool[k]["path"]), frames)
            cells.extend((image, f"{k} source {n}") for n, image in zip(frames, images))
        board(cells, dest, 5)
    return [dest], keys


def sample_pages(folder, src):
    folder.mkdir(parents=True, exist_ok=True)
    cells = []
    for k, v in src.items():
        idx = sorted(set(list(range(0, v["frames"], 30)) + [v["frames"] - 1]))
        cells.extend(
            (im, f"{k}  f{i}") for i, im in zip(idx, indexed_frames(v["path"], idx))
        )
    pages = []
    for a in range(0, len(cells), 30):
        dest = folder / f"page{a // 30}.jpg"
        board(cells[a : a + 30], dest, 5)
        pages.append(dest)
    return pages


if __name__ == "__main__":
    common = read(r / "common.json")
    keys = common["windows"]["picks"]
    sources = load_assets(keys)
    with ThreadPoolExecutor(3) as ex:
        notes = dict(zip(keys, ex.map(lambda k: source_note(k, ask), keys)))
    save(r / "initial-pool.json", sources)
    save(r / "initial-notes.json", notes)
    print("source material ready", len(keys), flush=True)
