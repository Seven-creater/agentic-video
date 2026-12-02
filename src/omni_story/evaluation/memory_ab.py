"""Paired comparison: the same held-out templates run with the material memory off and on.

User rule 11-20: the self-evolving library is judged by cumulative benefit over a batch, not by
one film. Each pair is (template, run with memory off, run with memory on, library size when the
"on" run started). For every run this reads only what the run itself recorded:

- cost:      model requests and reasoning tokens per stage, windows watched, model-busy time (union
             of request intervals, so pauses before a resume do not count) and wall time
- quality:   the independent reference-fidelity report (story/picture/script/lipsync)
- usage:     memory mouth hints offered (locked_mouth_hints.json, written by the memory branch;
             absent for memory-off runs) and, per voiced on-screen frame, whether the chosen cut
             sits inside a hint for the same actor (adopted)
- harm:      adopted frames the picture review did not confirm (<selected>_score.json confirmed_at)

Output: per-pair deltas, per-stage totals, and a curve over library size. No paid calls.
"""
from __future__ import annotations

import argparse
import glob
import json
import re
from datetime import datetime
from pathlib import Path

POLICY = 'memory_ab_v1'
STAGES = (  # first matching prefix wins
    ('reference', ('reference', 'material_scene_transcript', 'material_scene_turn', 'material_scene_split')),
    ('memory', ('material_scene_memory',)),  # cost of the memory itself
    ('selection', ('material_scene_browser', 'material_scene_sequence')),
    ('discovery', ('material_scene_discovery',)),
    ('script', ('material_scene_script',)),
    ('edit', ('material_scene_scene_sources', 'material_scene_speaker', 'material_scene_dialogue_scene',
              'material_scene_draft', 'material_scene_revision', 'material_scene_choose')),
)
WATCH = re.compile(r'_(vl_[0-9a-f]{8,})')  # a library window the model was shown


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def stage_of(name):
    for stage, prefixes in STAGES:
        if name.startswith(prefixes):
            return stage
    return 'other'


def when(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def run_stats(trial):
    """Cost of one run from every ledger under it (creative, isolated pages, preview requests)."""
    trial = Path(trial)
    calls = {}  # a reused request can be copied into a second ledger; count it once
    for ledger in glob.glob(str(trial / '**' / 'library_state.json'), recursive=True):
        try:
            rows = read(ledger).get('calls', [])
        except (ValueError, OSError):
            continue
        for c in rows:
            if isinstance(c, dict) and c.get('name'):
                calls.setdefault((c.get('request_sha256'), c.get('submitted_at'), c['name']), c)
    calls = list(calls.values())
    stages, watched, starts, ends = {}, set(), [], []
    for c in calls:
        row = stages.setdefault(stage_of(c['name']), dict(requests=0, repairs=0, reasoning_tokens=0, seconds=0.0))
        row['requests'] += 1
        row['repairs'] += 1 if c.get('repair_of') else 0
        usage = c.get('usage') or {}
        row['reasoning_tokens'] += ((usage.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0)
        a, b = when(c.get('submitted_at')), when(c.get('completed_at'))
        if a and b:
            row['seconds'] += (b - a).total_seconds()
            starts.append(a)
            ends.append(b)
        m = WATCH.search(c['name'])
        if m:
            watched.add(m.group(1))
    for row in stages.values():
        row['seconds'] = round(row['seconds'], 1)
    busy, edge = 0.0, None
    for a, b in sorted(zip(starts, ends)):
        if edge is None or a > edge:
            busy, edge = busy + (b - a).total_seconds(), b
        elif b > edge:
            busy, edge = busy + (b - edge).total_seconds(), b
    return dict(trial=str(trial), requests=len(calls), stages=stages, windows_watched=len(watched),
                busy_s=round(busy, 1),
                wall_s=round((max(ends) - min(starts)).total_seconds(), 1) if starts else None)


def quality(report_path):
    if not report_path or not Path(report_path).is_file():
        return None
    r = read(report_path)
    return {k: r[k]['score'] for k in ('story', 'picture', 'script', 'lipsync') if k in r}


def adoption(hints, cuts, lines, score):
    """Voiced on-screen frames whose chosen source frame lies in a memory hint for that actor."""
    confirmed = {l['id']: set(l.get('confirmed_at') or ()) for l in score.get('lines', [])}
    voiced = adopted = kept = 0
    for line in lines:
        if not line.get('on_screen', True):
            continue
        for n in line.get('voice_frames') or ():
            voiced += 1
            cut = next((c for c in reversed(cuts) if c['at'] <= n), None)
            if cut is None:
                continue
            f = cut['in'] + n - cut['at']
            if any(h['actor'] == line['actor'] and h['start'] <= f < h['end'] for h in hints.get(cut['clip'], ())):
                adopted += 1
                kept += n in confirmed.get(line['id'], ())
    return dict(hint_spans=sum(len(v) for v in hints.values()), voiced_frames=voiced,
                adopted_frames=adopted, adopted_confirmed=kept, adopted_unconfirmed=adopted - kept)


def usage(trial):
    """Memory hints of every dialogue edit in the run, judged against the version that was kept."""
    found = glob.glob(str(Path(trial) / '**' / 'locked_mouth_hints.json'), recursive=True)
    if not found:
        return None
    total = dict(edits=0, hint_spans=0, voiced_frames=0, adopted_frames=0, adopted_confirmed=0, adopted_unconfirmed=0)
    for f in found:
        edit = Path(f).parent
        hints = read(f).get('hints') or {}
        try:
            chosen = read(edit / 'outcome.json')['selected']
            row = adoption(hints, read(edit / f'{chosen}_render.json')['cuts'],
                           read(edit.parent / 'bundle' / 'bundle.json')['lines'], read(edit / f'{chosen}_score.json'))
        except (OSError, KeyError, ValueError):
            row = dict(hint_spans=sum(len(v) for v in hints.values()))  # edit did not finish: offered only
        total['edits'] += 1
        for k, v in row.items():
            total[k] += v
    return total


def delta(on, off):
    if on is None or off is None:
        return None
    return round(on - off, 1)


def compare(manifest):
    m = read(manifest)
    pairs = []
    for p in m['pairs']:
        off, on = run_stats(p['off']['trial']), run_stats(p['on']['trial'])
        qo, qn = quality(p['off'].get('report')), quality(p['on'].get('report'))
        sel = lambda s: s['stages'].get('selection', {})
        pairs.append(dict(template=p['template'], library_size=p.get('library_size'),
            off=dict(stats=off, quality=qo), on=dict(stats=on, quality=qn, memory=usage(p['on']['trial'])),
            delta=dict(requests=on['requests'] - off['requests'],
                       selection_requests=sel(on).get('requests', 0) - sel(off).get('requests', 0),
                       selection_seconds=round(sel(on).get('seconds', 0) - sel(off).get('seconds', 0), 1),
                       windows_watched=on['windows_watched'] - off['windows_watched'],
                       busy_s=delta(on['busy_s'], off['busy_s']),
                       wall_s=delta(on['wall_s'], off['wall_s']),
                       **{k: delta((qn or {}).get(k), (qo or {}).get(k)) for k in ('story', 'picture', 'script', 'lipsync')})))
    curve = {}
    for p in pairs:
        if p['library_size'] is not None:
            bucket = curve.setdefault(p['library_size'], [])
            bucket.append(p['delta'])
    summary = dict(policy=POLICY, pairs=pairs, curve={
        size: {k: round(sum(d[k] for d in ds if d[k] is not None) / max(1, sum(1 for d in ds if d[k] is not None)), 1)
               for k in ds[0]} for size, ds in sorted(curve.items())})
    return summary


def markdown(s):
    out = ['# 素材记忆开 / 关对照', '',
           '负数表示开记忆后更省（请求、看片、耗时），正数表示开记忆后分数更高。', '',
           '“记忆”一列是开记忆那次：提供的线索段数 / 有声帧 / 采纳帧 / 采纳后复核确认 / 采纳后复核未确认。', '',
           '| 模板 | 库规模 | 请求 | 选材请求 | 选材秒 | 看片窗口 | 模型忙碌秒 | 剧情 | 画面 | 台词 | 口型 | 记忆 |',
           '|---|---|---|---|---|---|---|---|---|---|---|---|']
    for p in s['pairs']:
        d, u = p['delta'], p['on']['memory'] or {}
        out.append('| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |' % (
            p['template'], p['library_size'], d['requests'], d['selection_requests'], d['selection_seconds'],
            d['windows_watched'], d['busy_s'], d['story'], d['picture'], d['script'], d['lipsync'],
            '/'.join(str(u.get(k, '—')) for k in ('hint_spans', 'voiced_frames', 'adopted_frames', 'adopted_confirmed', 'adopted_unconfirmed'))))
    if s['curve']:
        out += ['', '## 按库规模平均', '', '| 库规模 | 请求 | 选材秒 | 看片窗口 | 画面 | 口型 |', '|---|---|---|---|---|---|']
        for size, d in s['curve'].items():
            out.append(f"| {size} | {d['requests']} | {d['selection_seconds']} | {d['windows_watched']} | {d['picture']} | {d['lipsync']} |")
    return '\n'.join(out) + '\n'


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--manifest', required=True, help='{"pairs":[{"template","library_size","off":{"trial","report"},"on":{...}}]}')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    s = compare(a.manifest)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'memory_ab.json').write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding='utf-8')
    (out / 'memory_ab.md').write_text(markdown(s), encoding='utf-8')
    print(json.dumps({p['template']: p['delta'] for p in s['pairs']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
