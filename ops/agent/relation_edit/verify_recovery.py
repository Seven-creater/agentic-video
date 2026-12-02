"""Replay just the historical first failure, then let live GLM choose its correction."""

import argparse
from pathlib import Path
from action_io import native_action
from media_tools import read, save, sha, expand
from model_request import Gateway
from selection_trial import edit_from_endpoints


def verify(archive, root):
    ledger = archive / "ledger"
    orig = next(ledger.glob("*-A-edl/request.json"))
    keydir = orig.parent
    req = read(orig)
    choice = read(keydir / "response.json")["response"]
    pool = read(archive / "initial-pool.json")
    import json

    cuts = json.loads(
        choice["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    )["cuts"]
    total = cuts[-1]["end"]
    paths = {sha(p) + p.suffix: p for p in (archive / "A/sheets").glob("*.jpg")}
    media = [paths[key] for key in req["media"]]
    root.mkdir(exist_ok=True, parents=True)
    live = Gateway(root)
    live.set_budget("five-", 3, 45000)

    class Replay:
        def __init__(self):
            self.root = root
            self.restored = False

        def call(self, key, *a, **kw):
            if not self.restored:
                self.restored = True
                return choice
            return live.call(key, *a, **kw)

    _, args, msg = native_action(
        Replay(),
        "five-native",
        req["prompt"],
        req["tools"],
        lambda name, a: edit_from_endpoints(a["cuts"], total, pool),
        media,
        limit=req["max_tokens"],
    )
    checked = edit_from_endpoints(args["cuts"], total, pool)
    old_pos = kept = 0
    mapping = expand(checked)
    for row in cuts:
        length = row["end"] - old_pos
        if 0 <= row["start"] and row["start"] + length <= pool[row["source"]]["frames"]:
            kept += sum(
                pair == (row["source"], row["start"] + i)
                for i, pair in enumerate(mapping[old_pos : row["end"]])
            )
        old_pos = row["end"]
    record = {
        "replayed_call": choice["choices"][0]["message"]["tool_calls"][0]["id"],
        "actual_action": msg["tool_calls"][0]["function"]["name"],
        "actual_cuts": args["cuts"],
        "individually_valid_original_frames_kept_at_same_output": kept,
        "total": len(mapping),
    }
    save(root / "outcome.json", record)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    verify(args.archive, args.output)
