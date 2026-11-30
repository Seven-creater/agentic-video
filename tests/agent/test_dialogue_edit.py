import json
import subprocess

import pytest

from omni_story.agent import media
from omni_story.agent.dialogue_edit import (
    assemble,
    free_windows,
    picture_options,
    select_exchange,
)
from omni_story.agent.redub import checked_framing, resolve_timeline


class Replies:
    def __init__(self, reply):
        self.reply = reply

    def ask(self, stage, task, inputs, validate):
        return validate(self.reply)


def test_event_is_confined_to_one_line_even_for_overlapping_source_ids():
    sources = {
        'scene:1': {
            'source_sha': 'film',
            'start': 2,
            'seconds': 2,
            'action': '打开信封',
        },
        'scene:2': {
            'source_sha': 'film',
            'start': 1,
            'seconds': 4,
            'action': '回到桌边',
        },
        'scene:3': {'source_sha': 'film', 'start': 5, 'seconds': 2, 'action': '侧面'},
    }
    data = {
        'coverage': {
            'events': [{'line': 2, 'shot': 'scene:1', 'aliases': [], 'what': '开信'}]
        },
        'old_cuts': [
            {'line': n, 'shot': 'scene:1', 'offset': 0.3, 'frames': 22} for n in (2, 4)
        ],
        'recording': [[1, '记者', '', 30], [2, '编辑', '', 22]],
        'cast': {'记者': '黑衣', '编辑': '长发'},
        'observations': {key: {'observation': '已看原片'} for key in sources},
    }
    model = Replies(
        {
            'cards': [
                ['scene:2', '记者', 0, 120, [0, 0, 100]],
                ['scene:3', '编辑', 0, 60, [0, 0, 100]],
            ]
        }
    )
    cards = picture_options(model, data, sources)
    assert [
        (v['start'], v['end']) for v in cards.values() if v['shot'] == 'scene:2'
    ] == [(0, 30), (90, 120)]
    event = next(k for k, v in cards.items() if v['kind'] == 'event')
    portrait = next(k for k, v in cards.items() if v['role'] == '编辑' and k != event)
    assert assemble(data['recording'][1], [event], cards)[0]['offset'] == 0.3
    for slot, picks in [
        (data['recording'][0], [event]),
        (data['recording'][1], [portrait]),
    ]:
        with pytest.raises(ValueError, match='动作卡'):
            assemble(slot, picks, cards)
    assert free_windows(0, 12, [(8, 10), (2, 5), (4, 8)]) == [(0, 2), (10, 12)]


def test_returns_to_portraits_on_turns_and_preserves_crop_and_clock():
    slots = [[i, r, '', 9] for i, r in enumerate(['记者', '编辑', '记者', '编辑'], 1)]
    cards = {
        s: {
            'shot': s,
            'role': r,
            'start': 0,
            'end': 9,
            'framing': [10, 10, 80],
            'kind': 'portrait',
        }
        for s, r in [('a', '记者'), ('b', '编辑')]
    }
    with pytest.raises(ValueError, match='第一镜'):
        assemble(slots[1], ['a', 'b'], cards, changes_speaker=True)
    with pytest.raises(ValueError, match='核心交锋'):
        assemble(slots[1], ['b', 'a'], cards, changes_speaker=True, hold_speaker=True)
    picks = [['a'], ['b', 'a'], ['a'], ['b']]
    lines = [
        assemble(slot, ids, cards, changes_speaker=i > 0)
        for i, (slot, ids) in enumerate(zip(slots, picks))
    ]
    clock = [{'line': n, 'role': r, 'frames': f} for n, r, _, f in slots]
    timeline = resolve_timeline(
        {'lines': lines, 'cast': {'记者': '黑衣', '编辑': '长发'}},
        clock,
        {'a': {'seconds': 0.3}, 'b': {'seconds': 0.3}},
    )
    assert [r[0]['shot'] for r in lines] == ['a', 'b', 'a', 'b']
    assert lines[1][0]['frames'] >= 5
    assert timeline[-1]['end_frame'] == 36
    assert all(c['framing'] == [10, 10, 80] for c in timeline)
    with pytest.raises(ValueError, match='越过'):
        checked_framing([30, 0, 80])


def test_exchange_accepts_verified_echo_of_rows_only():
    rows = [
        [1, '甲', '位置', 30],
        [2, '乙', '询问', 30],
        [3, '甲', '回答', 30],
        [4, '甲', '补充', 30],
    ]
    assert select_exchange(Replies({'lines': rows[1:3]}), rows) == [2, 3]
    with pytest.raises(ValueError):
        select_exchange(Replies({'lines': [[2, '甲', '改写', 30]]}), rows)


def test_silent_review_proxy_contains_no_audio_stream(tmp_path):
    source = tmp_path / 'input.mp4'
    media.ff(
        '-f',
        'lavfi',
        '-i',
        'color=c=red:s=96x54:r=30',
        '-f',
        'lavfi',
        '-i',
        'sine=frequency=400',
        '-t',
        1.2,
        '-c:v',
        'libx264',
        '-c:a',
        'aac',
        source,
    )

    def streams(path):
        return [
            s['codec_type']
            for s in json.loads(
                subprocess.check_output(
                    ['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', path]
                )
            )['streams']
        ]

    assert streams(source) == ['video', 'audio']
    dest = tmp_path / 'blind.mp4'
    media.proxy(source, 0, 1, dest, silent=True)
    assert streams(dest) == ['video']


def test_review_of_rendered_crop_can_reject_a_false_speaker(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from omni_story.agent.dialogue_edit import check_portrait_framing
    from omni_story.agent.session import Session

    source = tmp_path / 'source.mp4'
    media.ff(
        '-f',
        'lavfi',
        '-i',
        'testsrc2=s=128x72:r=30',
        '-t',
        1.2,
        '-c:v',
        'libx264',
        source,
    )

    def watch(root, config, strip, start, end, question, *, silent):
        assert strip.is_file() and 0 < end <= 1.2 and silent
        return {'observation': '取景比较已看', 'observation_id': strip.parent.name}

    monkeypatch.setattr(media, 'view', watch)
    sources = {
        k: {'source_sha': 'same-file', 'source': str(source), 'start': t}
        for k, t in [('p', 0), ('q', 0.1), ('z', 0.2)]
    }
    cards = {
        key: {
            'shot': key,
            'role': role,
            'kind': 'portrait',
            'start': 0,
            'end': 15,
            'framing': [15, 0, 50],
        }
        for key, role in [('p', '记者'), ('q', '编辑'), ('z', '记者')]
    }
    with Session(tmp_path / 'run') as session:
        result = check_portrait_framing(
            session,
            SimpleNamespace(config={}),
            Replies({'choices': {'p': 'A', 'q': 'C', 'z': 'X'}, 'choice': 'A'}),
            {'cast': {'记者': '眼镜', '编辑': '长发'}},
            cards,
            sources,
        )
    assert result['p']['framing'] == [0, 0, 100]
    assert result['q']['framing'] == [7, 0, 75]
    assert result['z']['kind'] == 'shared'
    assert result['z']['role'] == '@ensemble'


def test_reviewed_timeline_locks_through_the_public_tool(tmp_path, monkeypatch):
    from omni_story.agent import dialogue_edit as editor
    from omni_story.agent import redub
    from omni_story.agent.session import Session
    from omni_story.agent.tools import Tools
    from omni_story.library.media import sha256_file

    clock = {
        'lines': [
            {'line': 1, 'role': '甲', 'frames': 12},
            {'line': 2, 'role': '乙', 'frames': 12},
        ]
    }
    recording = [[1, '甲', '一句', 12], [2, '乙', '二句', 12]]
    cards = {
        key: {
            'kind': 'portrait',
            'role': r,
            'shot': key,
            'start': 0,
            'end': 30,
            'framing': [0, 0, 100],
        }
        for key, r in [('a', '甲'), ('b', '乙')]
    }
    shots = {key: {'shot': key, 'seconds': 1} for key in cards}
    cast = {'甲': '长发', '乙': '眼镜'}
    film = tmp_path / 'clip.mp4'
    film.write_bytes(b'rendered-artifact')
    sha = sha256_file(film)
    ref = 'a' * 64
    review = {
        'unclear': [],
        'source_sha256': sha,
        'matches': 2,
        'core_matches': 2,
        'clear_switches': 1,
        'observations': [{'observation_id': ref}],
    }
    monkeypatch.setattr(editor, 'picture_options', lambda *a: cards)
    monkeypatch.setattr(editor, 'check_portrait_framing', lambda *a: cards)
    monkeypatch.setattr(editor, 'select_exchange', lambda *a: [1, 2])
    monkeypatch.setattr(editor, 'plan_turns', lambda *a, **kw: {'1': ['a'], '2': ['b']})
    monkeypatch.setattr(
        redub,
        'render_locked',
        lambda *a, **kw: {
            'path': str(film),
            'sha256': sha,
            'preview_sha256': sha,
            'full_decode': True,
        },
    )
    monkeypatch.setattr(editor, 'silent_review', lambda *a: review)
    with Session(tmp_path / 'run') as session:
        with session.db:
            session.put('redub_clock', clock)
        session.call('scene', {}, lambda: {'shots': list(shots.values())})
        obs = session.root / 'vision' / ref
        obs.mkdir(parents=True)
        (obs / 'received.json').write_text('{}')
        tools = Tools(session)
        tools.footage = shots
        editor.finish_recut(
            session,
            tools,
            None,
            clock,
            {'cast': cast, 'previous_sha': 'previous', 'recording': recording},
            shots,
        )
        assert session.get('decisions')['scene']['evidence'] == [ref]
        assert tools.call('finish', {'status':'silent_reviewed','reason': '看过实际静音导出'})['sha256'] == sha
        with session.db:
            session.put('recut_source', 'previous')
        old = {'sha256': 'previous'}
        monkeypatch.setattr(editor, 'read_previous', lambda *a: (cast, old))
        assert editor.recut(session, tools, None, clock, tmp_path)['sha256'] == sha
        old['sha256'] = 'another'
        with pytest.raises(ValueError, match='粗剪已改变'):
            editor.recut(session, tools, None, clock, tmp_path)
