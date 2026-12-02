"""Reviewed cross-film evidence and versioned editing procedures, pinned at run start."""

import argparse
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from omni_story.library.media import sha256_file

from .session import digest, encode

STAGES = ('scene', 'dialogue')
ACTIONS = (
    'search',
    'scene',
    'neighbors',
    'look',
    'audition',
    'inspect_motion',
    'decide',
)
SHA = re.compile(r'[0-9a-f]{64}')


def default_store():
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    return state / 'omni_story' / 'editor_experience.sqlite'


def validate(row):
    if not isinstance(row, dict):
        raise TypeError('经验须为对象')
    if not isinstance(row.get('id'), str) or not re.fullmatch(
        r'[a-zA-Z0-9_.-]{1,80}', row['id']
    ):
        raise ValueError('经验须有稳定编号')
    if row.get('stage') not in STAGES or row.get('kind') not in (
        'case',
        'fact',
        'skill',
    ):
        raise ValueError('经验类型或决策阶段不明')
    if row.get('retired') is True:
        return
    kind = row['kind']
    if kind == 'skill':
        if "cues" in row and (
            not isinstance(row["cues"], list)
            or not 1 <= len(row["cues"]) <= 16
            or any(
                not isinstance(c, str) or not 0 < len(c.strip()) <= 40
                for c in row["cues"]
            )
        ):
            raise ValueError('Skill 的适用线索无效')
        steps = row.get('steps')
        if (
            row.get('track') not in ('stable', 'candidate')
            or not isinstance(steps, list)
            or not 1 <= len(steps) <= 5
            or any(
                not isinstance(s, dict)
                or s.get('tool') not in ACTIONS
                or not isinstance(s.get('action'), str)
                or not 0 < len(s['action'].strip()) <= 220
                for s in steps
            )
        ):
            raise ValueError('Skill 须有版本轨道和可执行步骤')
        return
    if not isinstance(row.get('text'), str) or not 0 < len(row['text'].strip()) <= 480:
        raise ValueError('请给出简短的实测事实或案例')
    if kind == 'case':
        cues = row.get('cues')
        if (
            not isinstance(cues, list)
            or not 1 <= len(cues) <= 16
            or any(not isinstance(c, str) or not 0 < len(c.strip()) <= 40 for c in cues)
        ):
            raise ValueError('案例须有适用线索')
    else:
        if (
            not SHA.fullmatch(str(row.get('source_sha', '')))
            or not isinstance(row.get('actor'), str)
            or not 0 < len(row['actor'].strip()) <= 100
        ):
            raise ValueError('素材事实缺少源文件指纹或演员')
        if any(
            type(row.get(k)) not in (int, float) or not math.isfinite(row[k])
            for k in ('start', 'end')
        ):
            raise ValueError('源区间必须是有限秒数')
        if not 0 <= row['start'] < row['end']:
            raise ValueError('源区间无效')


def publish(store, library_sha, rows, evidence_sha, expected_revision=None):
    if not all(SHA.fullmatch(v) for v in [library_sha, evidence_sha]):
        raise ValueError('索引与反馈证据须有 SHA-256')
    if not isinstance(rows, list) or not rows:
        raise ValueError('缺少待发布的反馈')
    for row in rows:
        validate(row)
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('一次反馈中不能重复同一编号')
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store, timeout=30)) as db, db:
        db.execute(
            'CREATE TABLE IF NOT EXISTS revisions (rev INTEGER PRIMARY KEY, library TEXT, name TEXT, value TEXT)'
        )
        db.execute('CREATE INDEX IF NOT EXISTS by_name ON revisions(library,name,rev)')
        db.execute('BEGIN IMMEDIATE')
        if expected_revision is not None:
            name, revision = expected_revision
            latest = db.execute("SELECT max(rev) FROM revisions WHERE library=? AND name=?",
                                (library_sha,name)).fetchone()[0]
            if latest != revision:
                raise ValueError("candidate revision changed since evaluation")
        for row in rows:
            value = encode(dict(row, evidence_sha256=evidence_sha))
            last = db.execute(
                'SELECT value FROM revisions WHERE library=? AND name=? ORDER BY rev DESC LIMIT 1',
                (library_sha, row['id']),
            ).fetchone()
            if not last or value != last[0]:
                db.execute(
                    'INSERT INTO revisions(library,name,value) VALUES (?,?,?)',
                    (library_sha, row['id'], value),
                )


def snapshot(store, library_sha, memory=True, track='stable'):
    if track not in ('stable', 'candidate', 'baseline'):
        raise ValueError('未知 Skill 轨道')
    rows = []
    if store.is_file():
        with closing(
            sqlite3.connect(store.resolve().as_uri() + '?mode=ro', uri=True)
        ) as db:
            # A candidate revision must not hide the active stable version of the same Skill.
            latest = db.execute(
                """SELECT rev,value FROM revisions WHERE rev IN
                (SELECT max(rev) FROM revisions WHERE library=? AND
                 (? != 'stable' OR json_extract(value, '$.track') IS NOT 'candidate'
                    OR json_extract(value, '$.retired') = 1)
                 GROUP BY name) ORDER BY rev DESC""",
                (library_sha, track),
            )
            for rev, value in latest:
                item = json.loads(value)
                if item.get('retired') or (item['kind'] != 'skill' and not memory):
                    continue
                if item['kind'] == 'skill' and (
                    track == 'baseline'
                    or (track == 'stable' and item['track'] != 'stable')
                ):
                    continue
                rows.append(dict(item, revision=rev, ref=f'{item["id"]}@{rev}'))
    return {'memory': memory, 'track': track, 'records': rows, 'sha256': digest(rows)}


# Small, inspectable vocabulary for recurrent editing faults. Literal cues remain valid.
_EDIT_CUES = (
    ("动作重播", "动作重复", "明显重播", "重播复用", "动作从头", "同一个动作又从头", "visible_restart"),
    ("说者不清", "谁在说", "说话人不清", "说者归属", "说者不明"),
    ("换演员", "人物不连续", "演员不一致", "角色断裂"),
    ("素材不足", "确实缺画面", "素材缺口"),
)


def cue_score(cues, goal):
    clauses = re.split(r"[，。；、！？,;\n]|但是|但|而且", goal)
    score = 0
    for cue in cues:
        terms = {cue}
        for group in _EDIT_CUES:
            if any(t in cue for t in group):
                terms.update(group)
        active = False
        for clause in clauses:
            for match in re.finditer(
                "|".join(map(re.escape, sorted(terms, key=len, reverse=True))), clause
            ):
                before, after = clause[: match.start()], clause[match.end() :]
                negative = re.search(
                    r"(没有|未见|未发现|未出现|无|不再|避免|无需|已(?:经)?(?:修复|解决|消除))[^，。；]{0,4}$",
                    before,
                )
                resolved = re.match(
                    r"(?:问题)?(?:现)?已(?:经)?(?:修复|解决|消失|消除)", after
                )
                unresolved = re.search(r"(?:没有|未|没)(?:能)?解决$", before)
                active = bool(unresolved or not (negative or resolved))
        score += int(active)
    return score


def context(snap, stage, goal):
    cases = []
    skills = []
    for row in snap['records']:
        if row['stage'] != stage:
            continue
        if row['kind'] == 'case':
            score = cue_score(row['cues'], goal)
            if score:
                cases.append(
                    (score, row['revision'], {'ref': row['ref'], 'text': row['text']})
                )
        if row['kind'] == 'skill':
            cues = row.get("cues", [])
            score = cue_score(cues, goal)
            if score or not cues:
                skills.append((score, row['track'] == snap['track'], row['revision'], row))
    cases.sort(key=lambda item: (item[0], item[1], item[2]['ref']), reverse=True)
    result = {'cases': [case for _, _, case in cases[:2]]}
    if skills:
        rule = max(skills, key=lambda value: value[:3])[3]
        result['skill'] = {'ref': rule['ref'], 'steps': rule['steps']}
    return result


def shot_facts(snap, shot):
    hits = []
    for f in snap['records']:
        if f['kind'] != 'fact' or f['source_sha'] != shot['source_sha']:
            continue
        start = max(shot['start'], f['start'])
        end = min(shot['end'], f['end'])
        if end > start:
            hits.append(
                {
                    'ref': f['ref'],
                    'actor': f['actor'],
                    'from_s': round(start - shot['start'], 4),
                    'to_s': round(end - shot['start'], 4),
                    'text': f['text'],
                }
            )
    return hits[:6]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--store', type=Path, default=default_store())
    p.add_argument('--library', type=Path, required=True)
    p.add_argument('--feedback', type=Path, required=True)
    p.add_argument('--evidence', type=Path, required=True)
    a = p.parse_args()
    packet = json.loads(a.feedback.read_text())
    library_sha = sha256_file(a.library / 'scene_pick/scenes.json')
    evidence_sha = sha256_file(a.evidence)
    if (
        packet['library_sha256'] != library_sha
        or packet['evidence_sha256'] != evidence_sha
    ):
        raise ValueError('反馈引用的素材库或证据文件与实际文件不符')
    publish(a.store, library_sha, packet['records'], evidence_sha)


if __name__ == '__main__':
    main()
