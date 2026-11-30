import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omni_story.agent.orchestrator import bind
from omni_story.agent.server import serve
from omni_story.agent.session import Session
from omni_story.agent.tools import Tools


class TestEditor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.s = self.open_session()
        self.tools = Tools(self.s)

    def open_session(self):
        session = Session(self.path)
        self.addCleanup(session.db.close)
        return session

    def test_stdio_handshake_and_saved_state_in_fresh_process(self):
        lines = [
            {
                'id': 1,
                'method': 'initialize',
                'params': {'protocolVersion': '2025-03-26'},
            },
            {'method': 'notifications/initialized'},
            {'id': 2, 'method': 'tools/list'},
            {
                'id': 3,
                'method': 'tools/call',
                'params': {'name': 'notes', 'arguments': {'text': '待看片'}},
            },
        ]
        result = subprocess.run(
            [sys.executable, '-m', 'omni_story.agent.server', str(self.path)],
            input=''.join(json.dumps(x) + '\n' for x in lines),
            text=True,
            capture_output=True,
            check=True,
        )
        replies = list(map(json.loads, result.stdout.splitlines()))
        self.assertEqual([r['id'] for r in replies], [1, 2, 3])
        self.assertIn('edit', [r['name'] for r in replies[1]['result']['tools']])
        self.assertEqual(self.tools.call('state', {})['notes'], '待看片')

    def test_killed_process_rolls_back_uncommitted_edit_and_preserves_prior(self):
        self.tools.call('notes', {'text': 'saved'})
        script = """from omni_story.agent.session import Session
import os,sys
s=Session(sys.argv[1])
def change():
    s.put('notes','uncommitted')
    os._exit(91)
s.call('notes',{},change)
"""
        p = subprocess.run([sys.executable, '-c', script, str(self.path)], check=False)
        self.assertEqual(p.returncode, 91)
        self.assertEqual(self.tools.call('state', {})['notes'], 'saved')
        self.assertIn(('notes', 'interrupted'), self.s.recent())

    def test_dub_reused_across_restart_and_edit_invalidates_preview(self):
        with self.s.db:
            self.s.put('reference_views', ['observed'])
        self.tools.call('story', {'card': '买卖双方争执升级'})
        args = {
            'cast': [{'role': '甲', 'actor': 'C1', 'voice': 'Ethan'}],
            'lines': [{'role': '甲', 'text': '真的？', 'shots': ['s/w/1']}],
        }
        with (
            patch('omni_story.agent.footage.Footage.shot', return_value={}),
            patch('omni_story.agent.footage.Footage.__init__', return_value=None),
        ):
            self.tools.manifest['library'] = '.'
            self.tools.call('edit', args)
            with patch(
                'omni_story.agent.media.dub_lines',
                return_value=[{'seconds': 1, 'role': '甲'}],
            ) as dub:
                self.tools.call('dub', {})
                fresh = Tools(self.open_session())
                fresh.call('dub', {})
                self.assertEqual(dub.call_count, 1)
            with self.s.db:
                self.s.put('preview', {'path': 'old'})
            self.tools.call('edit', args)
            self.assertEqual(self.s.get('preview'), {'path': 'old'})
            args['lines'][0]['text'] = '你看清楚。'
            self.tools.call('edit', args)
            self.assertIsNone(self.s.get('preview'))
            self.assertIsNone(self.s.get('speech'))

    def test_resume_rejects_changed_input(self):
        p = self.path / 'ref'
        p.write_bytes(b'one')
        s = self.path / 'scene_pick'
        s.mkdir()
        (s / 'scenes.json').write_bytes(b'{}')
        bind(self.s, p, self.path, self.path / 'config')
        p.write_bytes(b'two')
        with self.assertRaises(ValueError):
            bind(self.s, p, self.path, self.path / 'config')

    def test_story_needs_visual_evidence_and_preserves_it_on_resume(self):
        with self.assertRaisesRegex(ValueError, '听写'):
            self.tools.call('story', {'card': '只猜剧情'})
        with self.s.db:
            self.s.put('reference_views', ['v1'])
        self.tools.call('story', {'card': '看过对手反应'})
        self.assertEqual(self.open_session().get('story_evidence'), ['v1'])

    def test_official_vision_reply_survives_loss_of_caller_without_resending(self):
        from omni_story.agent import media

        source = self.path / 'source.mp4'
        source.write_bytes(b'fixture')

        def make_proxy(source, start, end, dest, masks):
            dest.write_bytes(b'proxy')

        def submitted(command, timeout):
            request = Path(command[-1])
            (request.parent / 'provider.json').write_text(
                json.dumps({'content': [{'type': 'text', 'text': '两人隔桌交谈'}]})
            )
            raise RuntimeError('caller interrupted after vendor confirmed')

        args = self.path, {'mcp_package_root': 'test'}, source, 0, 2, '谁在画面里？'
        with (
            patch.object(media, 'proxy', side_effect=make_proxy),
            patch.object(media, 'run', side_effect=submitted) as vendor,
            patch.object(media, 'proxy_streams', return_value=[{'codec_type':'video','nb_frames':'16'}]),
        ):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                media.view(*args)
            reply = media.view(*args)
            self.assertEqual(reply['observation'], '两人隔桌交谈')
            self.assertEqual(media.view(*args), reply)
            self.assertEqual(vendor.call_count, 1)

    def test_unknown_visual_submission_is_not_paid_twice(self):
        from omni_story.agent import media

        source = self.path / 'source.mp4'
        source.write_bytes(b'fixture')

        def make_proxy(source, start, end, dest, masks):
            dest.write_bytes(b'proxy')

        with (
            patch.object(media, 'proxy', side_effect=make_proxy),
            patch.object(media, 'run', side_effect=TimeoutError) as vendor,
        ):
            args = self.path, {'mcp_package_root': 'test'}, source, 0, 2, '动作？'
            with self.assertRaises(TimeoutError):
                media.view(*args)
            with self.assertRaisesRegex(RuntimeError, '结果未确认'):
                media.view(*args)
            self.assertEqual(vendor.call_count, 1)

    def test_parallel_restart_cannot_own_active_editor(self):
        with (
            self.s.lock('editor', blocking=False),
            self.assertRaises(BlockingIOError),
            self.open_session().lock('editor', blocking=False),
        ):
            self.fail('two owners')

    def test_incremental_edits_replay_without_duplicate_lines(self):
        with self.s.db:
            self.s.put('story_evidence', ['v'])
        self.tools.manifest['library'] = '.'
        cast = [{'role': '卖家', 'actor': 'C1', 'voice': 'Ethan'}]
        first = {'role': '卖家', 'text': '来看看。', 'shots': ['s1:1']}
        second = dict(first, text='你挑。')
        with (
            patch('omni_story.agent.footage.Footage.__init__', return_value=None),
            patch('omni_story.agent.footage.Footage.shot', return_value={}),
        ):
            self.tools.call('lines', {'start': 1, 'cast': cast, 'lines': [first]})
            for _ in range(2):
                result = self.tools.call('lines', {'start': 2, 'lines': [second]})
                self.assertEqual(result['next_line'], 3)
        self.assertEqual(self.s.get('edit')['lines'], [first, second])

    def test_recover_only_when_last_step_finished_with_length(self):
        from omni_story.agent.orchestrator import last_step

        p = self.path / 'agent-1.jsonl'
        p.write_text(
            '{"type":"text","part":{"text":"留用摊位"}}\n{"type":"step_finish","part":{"reason":"length"}}\n'
        )
        self.assertEqual(last_step(p), ('length', ['留用摊位']))
        with p.open('a') as f:
            f.write('{"type":"error"}\n')
        self.assertEqual(last_step(p), (None, ['留用摊位']))

    def test_unknown_tool_does_not_crash_server(self):
        out = io.StringIO()
        serve(
            io.StringIO(
                '{"id":1,"method":"tools/call","params":{"name":"missing"}}\n{"id":2,"method":"ping"}\n'
            ),
            out,
            self.tools,
        )
        a, b = map(json.loads, out.getvalue().splitlines())
        self.assertTrue(a['result']['isError'])
        self.assertEqual(b['result'], {})


if __name__ == '__main__':
    unittest.main()
