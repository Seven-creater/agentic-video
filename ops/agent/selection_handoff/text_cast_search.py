"""Historical text-selection CLI and replay entry point."""
import os
import sys
import time
import json
from pathlib import Path
from omni_story.app.domain.catalog import Catalog
from omni_story.app.infrastructure.media import read, save, sha
from omni_story.app.application.usecases.selection import cards, export_plan, pick, read_reference, source_range, validate_plan, valid_ref

if __name__ == "__main__":
    output = Path(sys.argv[1])
    output.mkdir(exist_ok=True, parents=True)
    began = output / "启动时间.json"
    if not began.exists():
        save(began, {"epoch": time.time()})
    if sys.argv[2] == "--replay-first":
        cat = Catalog(read(Path(os.environ["VIDEO_CATALOG"])))
        reference = read(output / "参考任务.json")
        shortlist = read(output / "粗选.json")
        choices = {
            s["id"]: {w for sid in s["ranked"] for w in cat.groups[sid]}
            for s in shortlist["scenes"]
        }
        receipt = output / "ledger" / "text-window" / "response.json"
        plan = json.loads(read(receipt)["response"]["choices"][0]["message"]["content"])
        if not validate_plan(plan, reference, cat, choices):
            raise ValueError("原始提议字段无法执行")
        replay = output / "首提议回放"
        replay.mkdir(exist_ok=True)
        save(
            replay / "来源.json",
            {"receipt": str(receipt), "sha256": sha(receipt), "provider_calls": 0},
        )
        export_plan(replay, cat, choices, plan)
        sys.exit(0)
    reference = read_reference(output, Path(sys.argv[2]))
    pick(output, Catalog(read(Path(os.environ["VIDEO_CATALOG"]))), reference)
    save(output / "选材完成时间.json", {"epoch": time.time()})

else:
    from omni_story.app.application.usecases import selection
    sys.modules[__name__] = selection
