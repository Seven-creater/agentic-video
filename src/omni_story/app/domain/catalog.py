"""Text index and continuous window lookup for the animation library."""

import math
import re
from collections import Counter, defaultdict


def terms(text):
    return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", text)) | set(
        re.findall(r"[A-Za-z0-9_]+", text.lower())
    )


class Catalog:
    def __init__(self, data):
        self.windows = data["windows"]
        self.scenes = data["scenes"]
        self.groups = defaultdict(list)
        self.text = {}
        for k, w in self.windows.items():
            self.groups[k.split(":")[0]].append(k)
            self.text[k] = " ".join((w["action"], w["speech"], " ".join(w["people"])))
        self.tokens = {k: terms(t) for k, t in self.text.items()}
        counts = Counter(t for ts in self.tokens.values() for t in ts)
        self.weight = {
            t: math.log1p(len(self.windows) / (1 + n)) for t, n in counts.items()
        }
        for keys in self.groups.values():
            keys.sort(
                key=lambda k: (self.windows[k]["start"], self.windows[k]["end"], k)
            )

    def rows(self, keys):
        return [
            {
                "id": k,
                "at": [self.windows[k]["start"], self.windows[k]["end"]],
                "picture": self.windows[k]["action"],
                "speech": self.windows[k]["speech"],
            }
            for k in keys
        ]

    def search(self, cues, offset):
        words = terms(" ".join(cues))
        ranked = []
        for scene, keys in self.groups.items():
            scores = [
                sum(self.weight[t] for t in sorted(words & self.tokens[k]))
                for k in keys
            ]

            # Rank scenes by their best adjoining windows; show the actual text, including adjacent evidence.
            def local_score(i):
                return scores[i] + 0.35 * sum(
                    scores[max(0, i - 1) : i] + scores[i + 1 : i + 2]
                )

            best = max(range(len(keys)), key=local_score)
            if local_score(best):
                ranked.append((-local_score(best), scene, best))
        ranked.sort()
        hits = []
        for _, scene, i in ranked[offset : offset + 7]:
            keys = self.groups[scene]
            hits.append(
                {
                    "scene": scene,
                    "anchor": keys[i],
                    "neighbors": self.rows(keys[max(0, i - 1) : i + 2]),
                }
            )
        return {"matches": len(ranked), "offset": offset, "hits": hits}

    def bounds(self, first, last):
        if first not in self.windows or last not in self.windows:
            raise ValueError("窗口不存在，用搜索或目录返回的原窗口号")
        x, y = self.windows[first], self.windows[last]
        if (
            x["source"] != y["source"]
            or x["start"] > y["start"]
            or not 0 < y["end"] - x["start"] <= 36.01
        ):
            raise ValueError("起止必须顺序一致、同源，连续预览至多36秒；缩短或分两次看")
        return x["source"], x["source_sha"], x["start"], y["end"]
