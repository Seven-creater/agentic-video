import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omni_story.agent import experience, media
from omni_story.agent.orchestrator import bind
from omni_story.agent.session import Session
from omni_story.agent.tools import Tools
from omni_story.library.media import sha256_file


class ExperienceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'scene_pick').mkdir()
        index = self.root / 'scene_pick/scenes.json'
        index.write_text('{}')
        self.library_sha = sha256_file(index)
        self.ref = self.root / 'ref'
        self.ref.write_bytes(b'reference')
        self.store = self.root / 'registry.sqlite'
        self.fact = {
            'id': 'observed',
            'kind': 'fact',
            'stage': 'dialogue',
            'source_sha': 'a' * 64,
            'actor': 'actor-blue',
            'start': 25,
            'end': 26,
            'text': '入点闭嘴',
        }
        self.skill = {
            'id': 'verify',
            'kind': 'skill',
            'stage': 'dialogue',
            'track': 'stable',
            'steps': [{'tool': 'audition', 'action': '核对演员嘴部'}],
        }

    def publish(self, *rows):
        experience.publish(self.store, self.library_sha, list(rows), 'b' * 64)

    def snap(self, **kwargs):
        return experience.snapshot(self.store, self.library_sha, **kwargs)

    def test_publish_is_atomic_scoped_and_idempotent(self):
        with self.assertRaises(ValueError):
            self.publish(self.fact, dict(self.fact, id=5))
        self.assertFalse(self.store.exists())
        self.publish(self.fact)
        prior = self.snap()
        self.publish(self.fact)
        self.assertEqual(prior, self.snap())
        self.assertEqual([], experience.snapshot(self.store, 'f' * 64)['records'])
        self.assertEqual([], self.snap(memory=False)['records'])

    def test_pending_revision_preserves_stable_and_retire_is_scoped_to_new_runs(self):
        self.publish(self.skill, self.fact)
        path = self.root / 'run'
        with Session(path) as session:
            bind(session, self.ref, self.root, self.ref, store=self.store)
            pinned = session.get('experience')
        self.publish(
            dict(
                self.skill,
                track='candidate',
                steps=[{'tool': 'decide', 'action': '记录不确定处'}],
            )
        )
        self.assertEqual(self.snap()['sha256'], pinned['sha256'])
        candidate = self.snap(memory=False, track='candidate')
        self.assertEqual(
            experience.context(candidate, 'dialogue', '')['skill']['steps'][0]['tool'],
            'decide',
        )
        self.assertEqual(self.snap(memory=False, track='baseline')['records'], [])
        self.publish(
            {
                'id': self.skill['id'],
                'stage': 'dialogue',
                'kind': 'skill',
                'retired': True,
            }
        )
        self.assertNotIn('skill', experience.context(self.snap(), 'dialogue', ''))
        with Session(path) as resumed:
            bind(resumed, self.ref, self.root, self.ref, store=self.store)
            self.assertEqual(resumed.get('experience'), pinned)
            with self.assertRaisesRegex(ValueError, '续跑'):
                bind(
                    resumed,
                    self.ref,
                    self.root,
                    self.ref,
                    store=self.store,
                    memory=False,
                )

    def test_offer_requires_actual_read_and_matching_source_interval(self):
        self.publish(self.fact)
        s = self.snap()
        shot = {'source_sha': self.fact['source_sha'], 'start': 25.25, 'end': 27}
        f = experience.shot_facts(s, shot)[0]
        self.assertEqual((f['actor'], f['from_s'], f['to_s']), ('actor-blue', 0, 0.75))
        self.assertEqual(experience.shot_facts(s, dict(shot, start=26)), [])
        self.assertEqual(experience.shot_facts(s, dict(shot, source_sha='d' * 64)), [])
        with Session(self.root / 'run') as se:
            with se.db:
                se.put('experience', s)
            tools = Tools(se)
            args = {
                'stage': 'dialogue',
                'choice': '第二段',
                'reason': '源画面可查',
                'evidence': [f['ref']],
            }
            with self.assertRaisesRegex(ValueError, '尚未'):
                tools.call('decide', args)
            self.assertIsNone(se.get('decisions'))

            class Catalog:
                def scene(self, scene, page, attach):
                    return {'shots': [{'experience': attach(shot)}]}

            tools.footage = Catalog()
            self.assertEqual(
                tools.call('scene', {'scene_id': 'test'})['shots'][0]['experience'], [f]
            )
            self.assertEqual(tools.call('decide', args)['evidence'], [f['ref']])
            self.assertEqual(
                tools.call('state', {})['decisions']['dialogue']['choice'], '第二段'
            )

    def test_goal_retrieves_only_relevant_stage_and_cases(self):
        row = {
            'kind': 'case',
            'stage': 'scene',
            'text': '先看两人围着什么',
            'cues': ['交易'],
        }
        self.publish(*(dict(row, id='case' + str(i)) for i in range(3)))
        s = self.snap()
        self.assertEqual(len(experience.context(s, 'scene', '有交易')['cases']), 2)
        self.assertEqual(experience.context(s, 'scene', '到门口问人')['cases'], [])
        self.assertEqual(experience.context(s, 'dialogue', '交易')['cases'], [])

    def test_scene_case_matches_story_even_when_the_short_goal_omits_its_cue(self):
        self.publish(
            {
                'id': 'transaction',
                'kind': 'case',
                'stage': 'scene',
                'cues': ['交易'],
                'text': '双方关系须可辨',
            }
        )
        with Session(self.root / 'run') as session:
            with session.db:
                session.put('experience', self.snap())
                session.put('reference_views', ['viewed'])
            ctx = Tools(session).call(
                'story',
                {'card': '两人原本在做交易。', 'main_goal': '从接近到相互敌视。'},
            )['decision_context']
            self.assertEqual(len(ctx['cases']), 1)
            self.assertEqual(ctx['goal'], '从接近到相互敌视。')

    def test_redub_retrieval_uses_the_scene_brief_on_resume(self):
        self.publish(
            {
                'id': 'prop',
                'kind': 'case',
                'stage': 'scene',
                'cues': ['物证'],
                'text': '原故事的物证',
            }
        )
        brief = {'place': '摊位', 'performers': '固定两人', 'interaction': '轮流交谈'}
        with Session(self.root / 'run') as session:
            with session.db:
                session.put('experience', self.snap())
                session.put('reference_views', ['viewed'])
            Tools(session).call(
                'story', {'card': '顾客找到物证', 'selection_brief': brief}
            )
        with Session(self.root / 'run') as session:
            ctx = Tools(session).call('state', {})['decision_context']
            self.assertEqual(ctx['selection_brief'], brief)
            self.assertEqual(ctx['cases'], [])
            self.assertNotIn('物证', ctx['goal'])

    def test_audition_uses_only_silent_requested_frames(self):
        source = self.root / 'fixture.mp4'
        subprocess.run(
            [
                'ffmpeg',
                '-loglevel',
                'error',
                '-f',
                'lavfi',
                '-i',
                'testsrc2=size=128x72:rate=30',
                '-f',
                'lavfi',
                '-i',
                'sine=frequency=440',
                '-t',
                '1',
                '-c:v',
                'libx264',
                '-pix_fmt',
                'yuv420p',
                '-c:a',
                'aac',
                str(source),
            ],
            check=True,
        )
        shot = {
            'source': str(source),
            'source_sha': sha256_file(source),
            'start': 0,
            'masks': [],
        }
        with patch.object(
            media,
            'view',
            return_value={'observation_id': 'v', 'observation': '独立观察'},
        ) as view:
            result = media.audition(
                self.root, {}, [(shot, 0.1, 8), (shot, 0.4, 9)], 'dialogue'
            )
            self.assertEqual(result['montage_frame_ranges_30fps'], [[0, 8], [8, 17]])
            self.assertIn('第2段[0.267,0.567)', view.call_args.args[5])
            self.assertEqual(view.call_args.kwargs['fps'], 30)
            clip = view.call_args.args[2]
            meta = json.loads(
                subprocess.check_output(
                    [
                        'ffprobe',
                        '-v',
                        'error',
                        '-show_streams',
                        '-of',
                        'json',
                        str(clip),
                    ]
                )
            )
            self.assertEqual(
                [(s['codec_type'], s['nb_frames']) for s in meta['streams']],
                [('video', '17')],
            )
            self.assertNotIn('交易', view.call_args.args[5])
