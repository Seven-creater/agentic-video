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
