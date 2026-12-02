import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from omni_story.agent import media
from omni_story.agent.metrics import summarize
from omni_story.agent.server import serve
from omni_story.agent.session import Session
from omni_story.agent.tools import Tools


class TestCastQueue(unittest.TestCase):
    def test_replay_uses_resolved_source_ranges_and_actual_in_points(self):
        shots = {
            'A': {'source_sha': 'video', 'start': 10, 'end': 12},
            'B': {'source_sha': 'video', 'start': 10.5, 'end': 12.5},
        }
        edit = {
            'lines': [
                {'role': 'buyer', 'shots': ['A']},
                {'role': 'seller', 'shots': ['B']},
            ]
        }
        speech = [{'seconds': 0.87}, {'seconds': 0.68}]
        result = media.adjacent_source_replays(edit, shots, speech)
        self.assertEqual(
            result, [{'lines': [1, 2], 'shots': ['A', 'B'], 'shared_source_s': 0.5}]
        )
        edit['lines'][1]['offsets'] = [0.5]
        self.assertEqual(media.adjacent_source_replays(edit, shots, speech), [])
        edit['lines'][1].update(shots=['A'], offsets=[0], role='buyer')
        self.assertEqual(
            media.adjacent_source_replays(edit, shots, speech)[0]['lines'], [1, 2]
        )
        edit['lines'] = [{'role': 'buyer', 'shots': ['A', 'A']}]
        self.assertEqual(
            media.adjacent_source_replays(edit, shots, speech[:1])[0]['lines'], [1, 1]
        )

    def test_exact_audio_clock_for_visual_review_and_validated_offsets(self):
        with tempfile.TemporaryDirectory() as tmp, Session(tmp) as s:
            t = Tools(s)
            t.manifest['library'] = tmp
            row = {'role': '甲', 'text': '你好', 'shots': ['s1:1']}
            cast = [{'role': '甲', 'actor': 'A', 'voice': 'Kai'}]
            with s.db:
                s.put('story_evidence', ['e'])
            with patch('omni_story.agent.tools.Footage') as lib:
                lib.return_value.shot.return_value = {'start': 40.0, 'end': 42.0}
                lib.return_value.people = {'A': {'appearance': '圆耳'}}
                for offsets in ([2], [], [float('inf')], ['1']):
                    with self.assertRaises(ValueError):
                        t.do_edit(cast, [dict(row, offsets=offsets)])
                t.call('edit', {'cast': cast, 'lines': [row, dict(row, offsets=[0.5])]})
                with s.db:
                    s.put('speech', [{'seconds': 0.87}, {'seconds': 0.68}])
                    s.put('preview', {'preview_sha256': 'abc'})
                with patch.object(
                    t, 'do_look', return_value={'observation': 'ok'}
                ) as look:
                    report = t.call('review_cast', {'start_line': 2, 'end_line': 2})
                    target, question, start, end = look.call_args.args
                    self.assertEqual((target, start, end), ('preview', 1, 2))
                    self.assertIn('圆耳', question)
                    self.assertEqual(report['preview_sha256'], 'abc')
                self.assertEqual(s.get('edit')['lines'][1]['offsets'], [0.5])

    def test_recut_only_changes_picture_and_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp, Session(tmp) as s:
            t = Tools(s)
            t.manifest['library'] = tmp
            with s.db:
                s.put('story_evidence', ['e'])
            cast = [{'role': '甲', 'actor': 'A', 'voice': 'Kai'}]
            row = {'role': '甲', 'text': '好', 'shots': ['A']}
            with patch('omni_story.agent.tools.Footage') as lib:
                lib.return_value.shot.return_value = {'start': 0, 'end': 3}
                lib.return_value.people = {'A': {'appearance': '尖耳'}}
                t.call('edit', {'cast': cast, 'lines': [row, row]})
                with s.db:
                    s.put('speech', [{'seconds': 1}, {'seconds': 1}])
                    s.put('preview', {'old': True})
                with self.assertRaisesRegex(ValueError, r'第2句 focus.*第2句 offsets'):
                    t.call(
                        'recut',
                        {
                            'changes': [
                                {
                                    'line': 2,
                                    'shots': ['B'],
                                    'focus': ['圆耳'],
                                    'offsets': [0, 1.4],
                                }
                            ]
                        },
                    )
                change = {'line': 2, 'shots': ['B'], 'offsets': [0.5], 'focus': ['甲']}
                for bad in [
                    dict(change, text='篡改'),
                    dict(change, focus=['乙']),
                    dict(change, line=5),
                ]:
                    with self.assertRaises(ValueError):
                        t.call('recut', {'changes': [change, bad]})
                    self.assertEqual(s.get('preview'), {'old': True})
                args = {'changes': [change]}
                self.assertEqual(t.call('recut', args)['saved_lines'], [2])
                self.assertIsNone(s.get('preview'))
                self.assertEqual(s.get('speech'), [{'seconds': 1}, {'seconds': 1}])
                with s.db:
                    s.put('preview', {'preview_sha256': 'B'})
                t.call('recut', args)
                self.assertEqual(s.get('preview'), {'preview_sha256': 'B'})
                with patch.object(t, 'do_look', return_value={}) as look:
                    for options, expects_focus in [
                        ({}, True),
                        ({'include_focus': False}, False),
                        ({'appearance_only': True}, False),
                    ]:
                        t.call(
                            'review_cast', {'start_line': 1, 'end_line': 2, **options}
                        )
                        self.assertEqual(
                            '指定以下画面主体' in look.call_args.args[1], expects_focus
                        )
                self.assertEqual(s.get('edit')['lines'][0], row)
                self.assertEqual(
                    s.get('edit')['lines'][1],
                    dict(row, shots=['B'], offsets=[0.5], focus=['甲']),
                )

    def test_local_search_returns_while_look_is_in_flight(self):
        entered, search_replied = Event(), Event()
        with tempfile.TemporaryDirectory() as tmp, Session(tmp) as s:

            def lines():
                for i, (name, args) in enumerate(
                    [
                        ('look', {'target': 'reference', 'question': 'q'}),
                        ('search', {'query': 'q'}),
                    ],
                    1,
                ):
                    yield (
                        json.dumps(
                            {
                                'id': i,
                                'method': 'tools/call',
                                'params': {'name': name, 'arguments': args},
                            }
                        )
                        + '\n'
                    )
                    if i == 1:
                        self.assertTrue(entered.wait(5))

            def view(**kwargs):
                entered.set()
                if not search_replied.wait(5):
                    raise RuntimeError('catalog stalled behind look')
                return {'ok': True}

            class Output(io.StringIO):
                def write(self, line):
                    if json.loads(line)['id'] == 2:
                        search_replied.set()
                    return super().write(line)

            out = Output()
            with (
                patch.object(Tools, 'do_look', side_effect=view),
                patch.object(Tools, 'do_search', return_value=[]),
            ):
                serve(lines(), out, Tools(s))
            replies = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual([x['id'] for x in replies], [2, 1])
            self.assertFalse(any(x['result'].get('isError') for x in replies))
            self.assertEqual(s.recent(), [('search', 'done'), ('look', 'done')])

    def test_finish_requires_current_preview_but_archived_final_can_replay(self):
        from omni_story.library.media import sha256_file

        with tempfile.TemporaryDirectory() as tmp, Session(tmp) as s:
            path = Path(tmp) / 'final.mp4'
            path.write_bytes(b'example')
            preview = {
                'path': str(path),
                'full_decode': True,
                'sha256': sha256_file(path),
                'preview_sha256': 'new',
            }
            with s.db:
                s.put('preview', preview)
                s.put('viewed_preview_sha256', 'old')
            tools = Tools(s)
            with self.assertRaisesRegex(ValueError, '当前版本'):
                tools.call('finish', {'reason': 'done'})
            with s.db:
                s.put('viewed_preview_sha256', 'new')
            with self.assertRaisesRegex(ValueError, '当前版本'):
                tools.call('finish', {'reason':'旧摘要不能证明已看整片'})
            with s.db:
                s.put('preview_review', {'version':'new','unreviewed_seconds':[]})
            final = tools.call('finish', {'reason': 'done'})
            with s.db:
                s.put('viewed_preview_sha256', None)
            self.assertEqual(tools.call('finish', {'reason': 'again'}), final)

    def test_legacy_db_migration_and_failed_calls_are_measured(self):
        with tempfile.TemporaryDirectory() as tmp:
            with closing(sqlite3.connect(Path(tmp) / 'session.sqlite')) as db, db:
                db.execute(
                    'CREATE TABLE events (id INTEGER PRIMARY KEY,at REAL,tool TEXT,args TEXT,status TEXT,result TEXT)'
                )
                db.execute("INSERT INTO events VALUES (1,0,'notes','{}','done',NULL)")
            with Session(tmp) as s:
                calls = [
                    ('unknown', {}),
                    ('look', {}),
                    ('notes', {'text': 'a', 'typo': 1}),
                ]
                data = [
                    {
                        'id': i,
                        'method': 'tools/call',
                        'params': {'name': n, 'arguments': a},
                    }
                    for i, (n, a) in enumerate(calls, 1)
                ]
                out = io.StringIO()
                serve(
                    io.StringIO(''.join(json.dumps(x) + '\n' for x in data)),
                    out,
                    Tools(s),
                )
                self.assertEqual(
                    sum(
                        json.loads(l)['result']['isError']
                        for l in out.getvalue().splitlines()
                    ),
                    3,
                )
                stats = summarize(s)
                self.assertEqual(len(stats['tool_timings']), 3)
                self.assertTrue(
                    all(t['status'] == 'error' for t in stats['tool_timings'])
                )
                self.assertEqual(s.get('notes'), None)
