import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from omni_story.agent.footage import Footage
from omni_story.agent.recorded_edit import Decisions
from omni_story.agent.redub import fit_to_recording, motion_marks, resolve_timeline


class MotionEditingTests(unittest.TestCase):
    def test_physical_order_is_source_scoped_and_independent_of_ids_and_people(self):
        f = Footage.__new__(Footage)
        f.default_source = None

        def scene(start, source, people):
            return {
                'source_start_s': start,
                'source_end_s': start + 4,
                'source_sha256': source,
                'characters': people,
                'record': 'indoor',
            }

        f.scenes = {
            'x': scene(62, 'film2', ['a']),
            'k': scene(80, 'film1', ['a']),
            'z': scene(60, 'film1', ['a', 'b']),
            'y': scene(24, 'film1', []),
        }
        self.assertEqual(
            [
                (n['scene'], n['side'], n['gap_s'], n['shared_people'])
                for n in f.neighbors('z')
            ],
            [('y', 'before', 32, []), ('k', 'after', 16, ['a'])],
        )
        self.assertEqual(f.neighbors('x'), [])

    def test_action_stays_inside_cut_and_pose_can_repeat_across_lines(self):
        for start in (0.25, 1.37, 2.04):
            marks = motion_marks(
                {
                    'pose': '侧身',
                    'changes': [
                        {
                            'before': start,
                            'after': start + 0.31,
                            'what': '将信封递给对方',
                        }
                    ],
                },
                4,
                'receipt',
            )
            shots = {
                'actor': {'seconds': 4, 'marks': marks},
                'listener': {'seconds': 2},
            }
            lines = [
                [
                    {'shot': 'actor', 'focus': '主持', 'anchor': marks[0]['id']},
                    {'shot': 'listener', 'focus': '@ensemble', 'position': 0},
                ],
                [{'shot': 'actor', 'focus': '主持', 'position': 30}],
                [{'shot': 'actor', 'focus': '主持', 'position': 30}],
            ]
            clock = [
                {'line': i + 1, 'role': r, 'frames': n}
                for i, (r, n) in enumerate([('主持', 42), ('嘉宾', 36), ('旁白', 36)])
            ]
            fitted = fit_to_recording(lines, clock, shots)
            cut = fitted[0][0]
            offset = round(cut['offset'] * 30)
            self.assertLessEqual(offset, marks[0]['first'])
            self.assertGreaterEqual(offset + cut['frames'], marks[0]['last'])
            self.assertEqual(fitted[1], fitted[2])
            timeline = resolve_timeline(
                {'cast': {'主持': '甲', '嘉宾': '乙', '旁白': '丙'}, 'lines': fitted},
                clock,
                shots,
            )
            self.assertEqual(timeline[-1]['end_frame'], 114)
            lines[0][0]['shot'] = 'listener'
            with self.assertRaisesRegex(ValueError, '不属于'):
                fit_to_recording(lines, clock, shots)

    def test_short_slot_does_not_silently_drop_action_onset(self):
        shots = {
            'door': {'seconds': 2, 'marks': [{'id': 'open', 'first': 13, 'last': 38}]}
        }
        with self.assertRaisesRegex(ValueError, '容不下完整动作'):
            fit_to_recording(
                [[{'shot': 'door', 'focus': '@action', 'anchor': 'open'}]],
                [{'line': 1, 'role': '旁白', 'frames': 24}],
                shots,
            )

    def test_resume_uses_same_receipt_and_reranks_changed_input(self):
        with TemporaryDirectory() as tmp:
            model = Decisions.__new__(Decisions)
            model.root = Path(tmp)
            model.key = 'test'
            model.model = 'demo'
            model.url = 'unused'
            response = {'choices': [{'message': {'content': '{"pick":"x"}'}}]}
            with patch(
                'omni_story.agent.recorded_edit.http_post', return_value=response
            ) as post:
                for brief in ('听讲', '听讲', '赛跑'):
                    self.assertEqual(
                        model.ask('rank', '选择', brief, lambda d: d['pick']), 'x'
                    )
                self.assertEqual(post.call_count, 2)

    def test_unknown_network_outcome_survives_restart_without_double_charge(self):
        with TemporaryDirectory() as tmp:
            model = Decisions.__new__(Decisions)
            model.root = Path(tmp)
            model.key = 'test'
            model.model = 'demo'
            model.url = 'unused'
            with patch(
                'omni_story.agent.recorded_edit.http_post', side_effect=TimeoutError
            ) as post:
                with self.assertRaisesRegex(RuntimeError, 'HTTP 状态'):
                    model.ask('rank', '选择', {}, dict)
                with self.assertRaisesRegex(RuntimeError, '已发送'):
                    model.ask('rank', '选择', {}, dict)
            self.assertEqual(post.call_count, 1)

    def test_motion_reads_native_source_and_shares_an_identical_physical_view(self):
        from omni_story.agent.session import Session
        from omni_story.agent.tools import Tools

        with TemporaryDirectory() as tmp, Session(tmp) as session:
            tools = Tools(session)
            tools.config = {}

            class FakeFootage:
                def shot(self, key):
                    return {
                        'source': str(Path(tmp) / 'clip.mp4'),
                        'start': 7.0,
                        'seconds': 2.0,
                        'masks': [{'x': 0.0, 'y': 0.5, 'w': 1.0, 'h': 0.5}],
                    }

            tools.footage = FakeFootage()
            reply = {
                'observation': '{"pose":"台边","changes":[]}',
                'observation_id': 'receipt',
            }
            with patch('omni_story.agent.media.view', return_value=reply) as view:
                rows = tools.call('inspect_motion', {'shots': ['a', 'b']})
                single = tools.call('inspect_motion', {'shot': 'b'})
            self.assertEqual(view.call_count, 1)
            self.assertEqual(len(view.call_args.args), 6)
            self.assertEqual(rows['a']['proxy'], 'source')
            self.assertEqual(single, rows['b'])

    def test_repair_only_resubmits_failed_audio_slots(self):
        from omni_story.agent.recorded_edit import plan_recorded_lines

        requests = []

        class Editor:
            def ask(self, stage, task, inputs, validate, budget):
                slots = [s[0] for s in inputs['slots']]
                requests.append(slots)
                choices = {str(i): [['source', 1, 50]] for i in slots}
                if len(requests) == 1:
                    choices['2'] = [['missing', 1, 50]]
                return validate({'picks': choices})

        rows = [{'line': i, 'role': '旁白', 'frames': 30} for i in (1, 2, 3)]
        chosen = plan_recorded_lines(
            Editor(),
            rows,
            {'cast': {'旁白': '主持人'}},
            {'source': {'seconds': 2}},
            {},
            {},
        )
        self.assertEqual(requests, [[1, 2, 3], [2]])
        self.assertEqual(len(chosen), 3)
