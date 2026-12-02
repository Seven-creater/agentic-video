import tempfile
import unittest
import wave
from pathlib import Path

from omni_story.agent.redub import bind_recording, fit_to_recording, resolve_timeline
from omni_story.agent.session import Session
from omni_story.library.media import sha256_file


class FixedDubClockTests(unittest.TestCase):
    def test_listener_cut_can_carry_voice_but_cannot_overrun_audio_or_source(self):
        clock = [
            {'line': 1, 'role': '甲', 'frames': 40},
            {'line': 2, 'role': '乙', 'frames': 20},
        ]
        shots = {'x': {'seconds': 1}}
        plan = {
            'cast': {'甲': '白色', '乙': '蓝色'},
            'lines': [
                [
                    {'shot': 'x', 'focus': '甲', 'frames': 20},
                    {'shot': 'x', 'focus': '乙'},
                ],
                [{'shot': 'x', 'focus': '乙'}],
            ],
        }
        rows = resolve_timeline(plan, clock, shots)
        self.assertEqual([r['end_frame'] for r in rows], [20, 40, 60])
        self.assertEqual(rows[1]['speaker'], '甲')
        plan['lines'][1][0]['offset'] = 0.5
        with self.assertRaisesRegex(ValueError, '放不下'):
            resolve_timeline(plan, clock, shots)

    def test_model_selects_shots_and_frame_allocator_obeys_source_capacity(self):
        clock = [{'line': 1, 'role': '甲', 'frames': 39}]
        sources = {'s': {'seconds': 0.3}, 't': {'seconds': 2.0}}
        picks = [
            [
                {'shot': 's', 'focus': '甲', 'position': 0},
                {'shot': 't', 'focus': '甲', 'position': 100},
            ]
        ]
        line = fit_to_recording(picks, clock, sources)[0]
        self.assertEqual([r['frames'] for r in line], [9, 30])
        self.assertEqual(line[1]['offset'], 1.0)
        with self.assertRaisesRegex(ValueError, '共 9 帧'):
            fit_to_recording([[picks[0][0]]], clock, sources)

    def test_flat_native_tool_call_locks_the_same_line_clock(self):
        from omni_story.agent.tools import Tools

        clock = {
            'lines': [
                {'line': 1, 'role': '甲', 'frames': 30},
                {'line': 2, 'role': '乙', 'frames': 20},
            ]
        }
        with tempfile.TemporaryDirectory() as folder, Session(folder) as s:
            with s.db:
                s.put('redub_clock', clock)
            s.call('scene', {}, lambda: {'shots': [{'shot': 's:1', 'seconds': 2}]})
            t = Tools(s)
            args = {
                'cast': {'甲': '白色', '乙': '蓝色'},
                'reason': '同一对人',
                'gap': '',
                'cuts': [
                    {'line': 1, 'shot': 's:1', 'focus': '甲', 'position': 0},
                    {'line': 2, 'shot': 's:1', 'focus': '乙', 'position': 50},
                ],
            }
            self.assertEqual(t.call('lock_redub', args)['frames'], 50)
            self.assertEqual([v['line'] for v in s.get('redub_timeline')], [1, 2])
            self.assertEqual(t.call('lock_redub', args)['frames'], 50)

    def test_fixed_recording_is_pinned_on_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / 'sound.wav'
            with wave.open(str(audio), 'wb') as w:
                w.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                w.writeframes(bytes(96000))
            line = {
                'line': 1,
                'role': '甲',
                'start_frame': 0,
                'end_frame': 30,
                'frames': 30,
            }
            clock = {'lines': [line], 'frames': 30, 'audio_sha': sha256_file(audio)}
            with Session(Path(directory) / 'run') as session:
                bind_recording(session, clock, audio)
            with Session(Path(directory) / 'run') as session:
                bind_recording(session, clock, audio)
                with self.assertRaisesRegex(ValueError, '已经绑定'):
                    bind_recording(
                        session, dict(clock, lines=[dict(line, role='乙')]), audio
                    )
                self.assertEqual(session.get('redub_clock'), clock)

    def test_preview_uses_locked_clock_and_can_resume(self):
        from unittest.mock import Mock

        from omni_story.agent import media
        from omni_story.agent.tools import Tools

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / 'source.mp4'
            audio = root / 'voice.m4a'
            media.ff(
                '-f',
                'lavfi',
                '-i',
                'color=c=red:s=160x90:r=30',
                '-t',
                1,
                '-c:v',
                'libx264',
                src,
            )
            media.ff(
                '-f',
                'lavfi',
                '-i',
                'sine=frequency=440:sample_rate=48000',
                '-t',
                1,
                '-c:a',
                'aac',
                audio,
            )
            clock = {
                'lines': [
                    {
                        'line': 1,
                        'role': '甲',
                        'start_frame': 0,
                        'end_frame': 30,
                        'frames': 30,
                    }
                ],
                'frames': 30,
                'audio_sha': sha256_file(audio),
            }
            with Session(root / 'run') as session:
                bind_recording(session, clock, audio)
                with session.db:
                    session.put(
                        'redub_timeline',
                        [
                            {
                                'line': 1,
                                'speaker': '甲',
                                'shot': 's:1',
                                'focus': '甲',
                                'offset': 0,
                                'frames': 30,
                                'start_frame': 0,
                                'end_frame': 30,
                            }
                        ],
                    )
                t = Tools(session)
                t.footage = Mock()
                t.footage.shot.return_value = {
                    'shot': 's:1',
                    'source': str(src),
                    'start': 0,
                    'source_sha': sha256_file(src),
                }
                preview = t.call('preview', {})
                self.assertEqual(preview['frames'], 30)
                self.assertTrue(preview['full_decode'])

                def packets(path):
                    return media.run(
                        [
                            'ffmpeg',
                            '-v',
                            'error',
                            '-i',
                            path,
                            '-map',
                            '0:a:0',
                            '-c:a',
                            'copy',
                            '-f',
                            'hash',
                            '-hash',
                            'sha256',
                            '-',
                        ]
                    )

                self.assertEqual(packets(preview['path']), packets(audio))
            with Session(root / 'run') as session:
                resumed = Tools(session)
                resumed.footage = Mock()
                self.assertEqual(
                    resumed.call('preview', {})['sha256'], preview['sha256']
                )
                resumed.footage.shot.assert_not_called()
