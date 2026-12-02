"""Search offline scene descriptions and address cuts by library evidence IDs."""

import json
import math
import re
from collections import Counter
from functools import cached_property
from pathlib import Path

from .session import digest


def terms(text):
    features = []
    for token in re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', text.lower()):
        if token.isascii():
            features.append(token)
        else:
            features.extend(token)
            features.extend(token[i : i + 2] for i in range(len(token) - 1))
    return features


def scene_fields(scene):
    people, text = scene
    fields = {}
    for part in text.split("|"):
        key, sep, val = part.partition("：")
        if not sep:
            key, sep, val = part.partition(":")
        if sep:
            fields[key.strip()] = val.strip()
        elif part.strip():
            fields.setdefault("原描述", []).append(part.strip())
    return {"people": people, "fields": fields}



class Footage:
    def __init__(self, root):
        from omni_story.library.scene_pick import load

        self.root = Path(root)
        data = load(self.root)
        if not data:
            raise ValueError('素材库缺少 scene_pick/scenes.json')
        self.scenes = data['scenes']
        self.default_source = data.get('source_sha256')
        self.people = data['characters']
        self.actors = {
            v['entity_id']: k for k, v in self.people.items() if v.get('entity_id')
        }

    @cached_property
    def source_order(self):
        groups = {}
        for sid, scene in self.scenes.items():
            source = scene.get('source_sha256') or self.default_source
            if not source:
                # Legacy multi-source indices only record identity on observations.
                sources = {
                    json.loads(self.observations[w].read_text())['window'][
                        'source_sha256'
                    ]
                    for w in scene['window_ids']
                    if w in self.observations
                }
                source = next(iter(sources)) if len(sources) == 1 else None
            if source:
                groups.setdefault(source, []).append(sid)
        result = {}
        for ids in groups.values():
            ids.sort(key=lambda key: (self.scenes[key]['source_start_s'], key))
            for index, sid in enumerate(ids):
                result[sid] = (
                    ids[max(0, index - 1) : index] + ids[index + 1 : index + 2]
                )
        return result

    def neighbors(self, sid):
        if sid not in self.scenes:
            raise ValueError('未知场景')
        scene = self.scenes[sid]
        result = []
        for key in self.source_order.get(sid, []):
            other = self.scenes[key]
            before = other['source_start_s'] < scene['source_start_s']
            gap = (
                scene['source_start_s'] - other['source_end_s']
                if before
                else other['source_start_s'] - scene['source_end_s']
            )
            result.append(
                {
                    'scene': key,
                    'side': 'before' if before else 'after',
                    'gap_s': round(gap, 3),
                    'shared_people': sorted(
                        set(scene['characters']) & set(other['characters'])
                    ),
                    'summary': other['record'][:450],
                }
            )
        return result

    @cached_property
    def index(self):
        counts = {sid: Counter(terms(v['record'])) for sid, v in self.scenes.items()}
        df = Counter()
        for row in counts.values():
            df.update(row.keys())
        return counts, df, sum(sum(r.values()) for r in counts.values()) / len(counts)

    def search(self, query):
        counts, df, avg = self.index
        query_terms = set(terms(query))
        hits = []
        for sid, row in counts.items():
            length = sum(row.values())
            score = sum(
                math.log1p((len(counts) - df[t] + 0.5) / (df[t] + 0.5))
                * row[t]
                * 2.2
                / (row[t] + 1.2 * (0.25 + 0.75 * length / avg))
                for t in query_terms
                if row[t]
            )
            if score:
                s = self.scenes[sid]
                hits.append(
                    (
                        score,
                        {
                            'scene': sid,
                            'people': s['characters'],
                            'summary': s['record'][:340],
                            'fields': {k:val[:140] for k,val in scene_fields([s['characters'],s['record']])['fields'].items()},
                            'matched_terms': sorted(t for t in query_terms if row[t]),
                        },
                    )
                )
        return [h for _, h in sorted(hits, key=lambda x: -x[0])[:8]]

    @cached_property
    def observations(self):
        windows = {}
        for path in (self.root / 'observations').glob('*.json'):
            item = json.loads(path.read_text())
            windows[item['observation_id']] = path
        return windows

    def parts(self, sid):
        if sid not in self.scenes:
            raise ValueError('未知场景；请用 search 返回的编号')
        scene = self.scenes[sid]
        parts = {}
        for wid in scene['window_ids']:
            p = self.observations.get(wid)
            if not p:
                continue
            value = json.loads(p.read_text())
            w, obs = value['window'], value['received_observation']
            local = {
                r['role_id']: self.actors.get(r.get('entity_id'))
                or r.get('appearance', '')
                for r in obs.get('roles', [])
            }
            for i, span in enumerate(obs.get('usable_ranges', []), 1):
                start = max(
                    scene['source_start_s'],
                    w['source_start_s'] + float(span['local_in_s']),
                )
                end = min(
                    scene['source_end_s'],
                    w['source_start_s'] + float(span['local_out_s']),
                )
                if end - start < 0.25:
                    continue
                shot = f'{sid}/{wid}/{i}'
                events = [
                    ev.get('observed_fact', '')
                    for ev in obs.get('events', [])
                    if ev['local_end_s'] > start - w['source_start_s']
                    and ev['local_start_s'] < end - w['source_start_s']
                ]
                parts[shot] = {
                    'shot': shot,
                    'seconds': round(end - start, 3),
                    'people': [local.get(k, k) for k in span.get('role_ids', [])],
                    'action': ' '.join(events)[:160],
                    'speech': str(span.get('speech_fit', ''))[:100],
                    'source': w['source_path'],
                    'source_sha': w['source_sha256'],
                    'start': start,
                    'end': end,
                    'masks': self.masks(w, obs, start, end),
                }
        return parts

    def masks(self, window, obs, start, end):
        p = self.root / 'subtitle_bands' / (window['source_sha256'] + '.json')
        band = json.loads(p.read_text())['region'] if p.is_file() else None
        regions = [band] if band else []
        for text in obs.get('source_text', []):
            box = text.get('box')
            if (
                not isinstance(box, list)
                or len(box) != 4
                or text.get('kind') not in ('dialogue', 'caption', 'subtitle')
            ):
                continue
            if (
                window['source_start_s'] + text['local_end_s'] <= start
                or window['source_start_s'] + text['local_start_s'] >= end
            ):
                continue
            x, y, w, h = map(float, box)
            if (
                band
                and x >= band['x']
                and y >= band['y']
                and x + w <= band['x'] + band['w']
                and y + h <= band['y'] + band['h']
            ):
                continue
            x1, y1 = max(0, x - 0.012), max(0, y - 0.012)
            x2, y2 = min(1, x + w + 0.012), min(1, y + h + 0.012)
            if x2 > x1 and y2 > y1:
                regions.append({'x': x1, 'y': y1, 'w': x2 - x1, 'h': y2 - y1})
        return list({digest(r): r for r in regions}.values())

    def scene(self, sid, page=1, fact_lookup=None):
        rows = list(self.parts(sid).values())
        offset = max(0, (int(page) - 1) * 12)
        return {
            'scene': sid,
            'people': {
                c: self.people.get(c, {}).get('appearance', '')
                for c in self.scenes[sid]['characters']
            },
            'count': len(rows),
            'page': page,
            'shots': [
                {
                    'shot': f'{sid}:{i}',
                    'seconds': r['seconds'],
                    'people': r['people'],
                    'action': r['action'][:75],
                    'speech': r['speech'][:40],
                    **(
                        {'experience': hits}
                        if fact_lookup and (hits := fact_lookup(r))
                        else {}
                    ),
                }
                for i, r in enumerate(rows[offset : offset + 12], offset + 1)
            ],
        }

    def shot(self, key):
        if isinstance(key, str) and ':' in key:
            sid, index = key.split(':', 1)
            rows = list(self.parts(sid).values())
            if index.isdecimal() and 1 <= int(index) <= len(rows):
                return rows[int(index) - 1]
        if not isinstance(key, str) or '/' not in key:
            raise ValueError('请从 scene 的 shots 中选完整 shot 编号')
        rows = self.parts(key.split('/')[0])
        if key not in rows:
            raise ValueError('无此镜头，可选 ' + ', '.join(list(rows)[:5]))
        return rows[key]
