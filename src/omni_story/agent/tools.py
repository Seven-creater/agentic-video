import json
import math
from functools import cached_property
from pathlib import Path

from omni_story.library.media import sha256_file

from . import experience, media
from .footage import Footage
from .tool_contract import validate
from .review_evidence import identified, missing_ranges

STRING = {'type': 'string'}
NUMBER = {'type': 'number'}
STRINGS = {'type': 'array', 'items': STRING}
CAST = {
    'type': 'array',
    'items': {
        'type': 'object',
        'properties': {
            'role': STRING,
            'actor': STRING,
            'voice': STRING,
            'sample': STRING,
        },
        'required': ['role', 'actor', 'voice'],
    },
}
LINES = {
    'type': 'array',
    'items': {
        'type': 'object',
        'properties': {
            'role': STRING,
            'text': STRING,
            'shots': STRINGS,
            'offsets': {'type': 'array', 'items': NUMBER},
            'focus': STRINGS,
        },
        'required': ['role', 'text', 'shots'],
    },
}
# Names, argument schemas and method signatures are shared across all templates.
SPECS = {
    'state': ('恢复工作进度，查看故事、已有时间线、配音、预览和近期观察。', {}, []),
    'notes': ('保存一段待办、选材或审片笔记。', {'text': STRING}, ['text']),
    'reference': (
        '读取原参考片时长与带时间的自动听写。结合 look 看影像和字卡。',
        {},
        [],
    ),
    'look': (
        '用视觉模型观看 reference、preview 或一个完整 shot ID，按段内起止秒提问。一次最多60秒。',
        {
            'target': STRING,
            'question': STRING,
            'start': NUMBER,
            'end': NUMBER,
            'silent': {'type': 'boolean'},
        },
        ['target', 'question'],
    ),
    'story': (
        '记录你从原片看出的角色、对白作用、事件递进、要保留的结尾。',
        {
            'card': STRING,
            'main_goal': STRING,
            'flexible': STRINGS,
            'selection_brief': {
                'type': 'object',
                'properties': {
                    'place': STRING,
                    'performers': STRING,
                    'interaction': STRING,
                },
                'required': ['place', 'performers', 'interaction'],
                'additionalProperties': False,
            },
        },
        ['card'],
    ),
    'decide': (
        '保存本次选场或选对白段的选择、依据与缺口。evidence 可引用本次收到的经验或试剪观察编号。',
        {
            'stage': STRING,
            'choice': STRING,
            'reason': STRING,
            'rejected': STRING,
            'pending': STRING,
            'evidence': STRINGS,
        },
        ['stage', 'choice', 'reason'],
    ),
    'audition': (
        '将1至3个真实源区间按顺序剪成无声小样，独立描述画面。stage 填 scene 或 dialogue，offset 是段内秒，frames 是30fps帧数。',
        {
            'stage': STRING,
            'clips': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'shot': STRING,
                        'offset': NUMBER,
                        'frames': {'type': 'integer'},
                    },
                    'required': ['shot', 'offset', 'frames'],
                    'additionalProperties': False,
                },
            },
        },
        ['stage', 'clips'],
    ),
    'search': (
        '用简短中文关键词检索动画全库。可多次查询空间关系、动作、人数和地点。',
        {'query': STRING},
        ['query'],
    ),
    'scene': (
        '查看场景内能剪的 shot 编号、人物、动作、口型与时长。每页12条。可指定 stage 为 scene 或 dialogue。',
        {'scene_id': STRING, 'page': {'type': 'integer'}, 'stage': STRING},
        ['scene_id'],
    ),
    'neighbors': (
        '查看同源前后两个真实场景及共有演员、间距和地点。',
        {'scene_id': STRING},
        ['scene_id'],
    ),
    'inspect_motion': (
        '从段头复看真实动作，返回可在锁片时引用的起止帧和可复用姿态。',
        {'shot': STRING, 'shots': STRINGS},
        [],
    ),
    'edit': (
        '保存或整体替换剪辑。cast 每个角色填 role、actor（场内人物编号或具体外观）、voice（Ethan/Moon/Kai/Cherry/Serena）。若找到3~8秒独立原声，sample 填其 shot 编号用于角色音色。lines 依次填 role、中文短台词、shots（一个或多个完整编号，可用听者反应）。每句按配音实际时长平分给所选镜头，短镜头尾帧延续。可用 offsets 为各镜头选段内入点秒数，默认零。可用 focus 逐镜注明预期画面主体，填已选角色名或 @action（物件、环境等动作）。',
        {'cast': CAST, 'lines': LINES},
        ['cast', 'lines'],
    ),
    'lines': (
        '分段保存台词和剪点。start 为一开始的行号，同一行号重放只覆盖对应行。已有 cast 可省略，首次可填 cast 和前几句。返回下一行号。',
        {'start': {'type': 'integer'}, 'cast': CAST, 'lines': LINES},
        ['start', 'lines'],
    ),
    'lock_redub': (
        '在已绑定的配音时钟上锁定演员和画面。每句一个数组，按录音次序。每刀写shot、段内offset、focus。最后一刀可省frames。也可逐刀只给 shot、focus、position(0至100)，工具在已选镜头内分配帧数。需要完整动作时用 inspect_motion 返回的 anchor 编号代替 position。',
        {
            'cast': {'type': 'object', 'additionalProperties': STRING},
            'lines': {
                'type': 'array',
                'items': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'shot': STRING,
                            'focus': STRING,
                            'position': NUMBER,
                            'anchor': STRING,
                            'framing': {
                                'type': 'array',
                                'items': {'type': 'integer'},
                                'minItems': 3,
                                'maxItems': 3,
                            },
                            'offset': NUMBER,
                            'frames': {'type': 'integer'},
                        },
                        'required': ['shot', 'focus'],
                    },
                },
            },
            'cuts': {
                'type': 'array',
                'description': '按顺序的扁平剪辑表；每行写所属句号。与lines二选一。',
                'items': {
                    'type': 'object',
                    'properties': {
                        'line': {'type': 'integer'},
                        'shot': STRING,
                        'focus': STRING,
                        'position': NUMBER,
                    },
                    'required': ['line', 'shot', 'focus', 'position'],
                },
            },
            'reason': STRING,
            'gap': STRING,
            'evidence': STRINGS,
        },
        ['cast', 'reason', 'gap'],
    ),
    'recut': (
        '按句号只换画面，自动保留配音、对白和选角。一次可改不相邻的句子。offsets 和 focus 与 edit 相同。',
        {
            'changes': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'line': {'type': 'integer'},
                        'shots': STRINGS,
                        'offsets': {'type': 'array', 'items': NUMBER},
                        'focus': STRINGS,
                    },
                    'required': ['line', 'shots'],
                    'additionalProperties': False,
                },
            }
        },
        ['changes'],
    ),
    'recall': (
        '按 state 中的观察编号取回已有的完整看片意见。',
        {'observation_id': STRING},
        ['observation_id'],
    ),
    'dub': (
        '合成当前台词，原声能用则复用角色音色，否则用所选预设。相同音色与文本复用。返回逐句秒数。',
        {},
        [],
    ),
    'preview': (
        '用现有配音和镜头生成带字幕预览；用 look(target="preview") 观看。',
        {},
        [],
    ),
    'review_cast': (
        '逐句看当前预览的人物和对手。起止句号都含，最多60秒。appearance_only 可先隐藏选角和台词提示，观察相邻画面的实际外观。',
        {
            'start_line': {'type': 'integer'},
            'end_line': {'type': 'integer'},
            'appearance_only': {'type': 'boolean'},
            'include_focus': {'type': 'boolean'},
        },
        ['start_line', 'end_line'],
    ),
    'finish': ('确认当前预览。完整交付需带声复看，证据不足可带缺口结束。', {'reason': STRING, 'status': {'type':'string','enum':['complete','silent_reviewed','incomplete']}}, ['reason']),
    'skill': (
        '读取按需剪辑经验。name选 scene、dialogue、reference、cast、cut、review。',
        {'name': STRING},
        ['name'],
    ),
}
SKILLS = {
    'reference': '先认清谁问谁答、情绪在哪一句变了、结尾靠什么动作成立。改编可换道具与措辞，保住对话作用。',
    'cast': '先看对手能否在同一空间完成整场戏。外观、对手位置与变化比精确匹配原片的衣服道具更重要。',
    'cut': '说话和听者反应都可以切。重要台词要让人看清说话者的表情，避免把离场或无关动作当作接话。',
    'dialogue': '台词随动画里的动作与道具改写，短句留接话空间。先听实际配音时长再决定是否拆镜头。',
    'review': '看成片的观众能否认出角色、听清对白、理解冲突升级和结尾。只改确实影响观看的地方。',
}


class Tools:
    def __init__(self, session):
        self.s = session
        self.manifest = session.get('manifest') or {}

    @cached_property
    def footage(self):
        return Footage(self.manifest['library'])

    @cached_property
    def config(self):
        return json.loads(Path(self.manifest['server']).read_text())

    def descriptions(self):
        return [
            {
                'name': k,
                'description': d,
                'inputSchema': {
                    'type': 'object',
                    'properties': p,
                    'required': r,
                    'additionalProperties': False,
                },
            }
            for k, (d, p, r) in SPECS.items()
        ]

    def call(self, name, args, received_at=None, action_id=None):
        def execute():
            if (
                not isinstance(name, str)
                or name not in SPECS
                or not isinstance(args, dict)
            ):
                raise ValueError('未知工具或无效参数')
            _, properties, required = SPECS[name]
            missing = [key for key in required if key not in args]
            extra = [key for key in args if key not in properties]
            if missing or extra:
                raise ValueError(
                    f'缺少字段 {missing}，未知字段 {extra}，可用字段 {list(properties)}'
                )
            validate({'type':'object','properties':properties,'required':required,'additionalProperties':False}, args)
            if self.s.get('final') and name not in ('state', 'finish', 'skill'):
                raise ValueError('此片已导出；state 可查询交付回执')
            return getattr(self, 'do_' + name)(**args)

        return self.s.call(
            name if isinstance(name, str) else '<invalid>', args, execute, received_at, action_id=action_id
        )

    def do_state(self):
        keys = [
            'story',
            'main_goal',
            'flexible',
            'decisions',
            'auditions',
            'notes',
            'edit',
            'preview',
            'final',
        ]
        if self.s.get('redub_clock'):
            keys.extend(['redub_clock', 'redub_cast', 'redub_timeline'])
        explored = self.s.db.execute(
            "SELECT args FROM events WHERE tool='scene' AND status='done' ORDER BY id"
        ).fetchall()
        return {
            **{k: self.s.get(k) for k in keys},
            'dubbed': bool(self.s.get('speech') or self.s.get('redub_clock')),
            'recent': self.s.recent(),
            'decision_context': self._context(
                'dialogue' if self.s.get('edit') else 'scene'
            ),
            'preview_review': self.s.get('preview_review', {}),
            'motion_shots': list(self.s.get('motion', {})),
            'seen_scenes': list(
                dict.fromkeys(json.loads(row[0])['scene_id'] for row in explored)
            ),
            'observations': [
                {'target': v['target'], 'id': v['id'], 'summary': v['answer'][:160]}
                for v in self.s.get('viewed', [])
            ],
        }

    def _context(self, stage):
        snap = self.s.get('experience')
        if not snap:
            return {}
        card = self.s.get('story') or ''
        goal = self.s.get('main_goal') or card
        # A short editorial goal may omit the interaction that makes a case relevant.
        cues = goal if goal == card else goal + '\n' + card
        brief = self.s.get('selection_brief')
        if brief:
            goal = '；'.join(
                brief[key] for key in ('place', 'performers', 'interaction')
            )
            cues = goal
        hints = experience.context(snap, stage, cues)
        refs = [c['ref'] for c in hints['cases']]
        if hints.get('skill'):
            refs.append(hints['skill']['ref'])
        self._offer(refs)
        return {
            'stage': stage,
            'goal': goal[:360],
            'flexible': self.s.get('flexible', []) if not brief else [],
            **({'selection_brief': brief} if brief else {}),
            **hints,
        }

    def _offer(self, refs):
        self.s.db.executemany(
            'INSERT OR IGNORE INTO experience_offers VALUES (?)', ((r,) for r in refs)
        )

    def do_decide(self, stage, choice, reason, pending='', evidence=None, rejected=''):
        if stage not in experience.STAGES or not all(
            isinstance(x, str) for x in (choice, reason, pending, rejected)
        ):
            raise ValueError('请给出有效阶段、方案、理由和待查问题')
        if (
            not choice.strip()
            or not reason.strip()
            or max(map(len, (choice, reason, pending, rejected))) > 800
        ):
            raise ValueError('决定或理由为空或过长')
        refs = [] if evidence is None else evidence
        if (
            not isinstance(refs, list)
            or len(refs) > 12
            or any(not isinstance(r, str) for r in refs)
        ):
            raise ValueError('evidence 须为本次收到的依据编号列表')
        for ref in refs:
            if self.s.db.execute(
                'SELECT 1 FROM experience_offers WHERE ref=?', (ref,)
            ).fetchone():
                continue
            if (
                experience.SHA.fullmatch(ref)
                and (self.s.root / 'vision' / ref / 'received.json').is_file()
            ):
                continue
            offered = [
                r[0]
                for r in self.s.db.execute(
                    'SELECT ref FROM experience_offers ORDER BY rowid DESC LIMIT 12'
                )
            ]
            observed = [a['observation_id'] for a in self.s.get('auditions', [])]
            raise ValueError(
                f'尚未在本次会话收到该依据：{ref[:100]}。请原样复制本次收到的编号：'
                + ', '.join(observed + offered)
            )
        decisions = self.s.get('decisions', {})
        decisions[stage] = {
            'choice': choice,
            'reason': reason,
            'rejected': rejected,
            'pending': pending,
            'evidence': refs,
        }
        self.s.put('decisions', decisions)
        return decisions[stage]

    def do_audition(self, stage, clips):
        if (
            stage not in experience.STAGES
            or not isinstance(clips, list)
            or not 1 <= len(clips) <= 3
        ):
            raise ValueError('每次选择一个阶段，并按顺序给 1 到 3 段画面')
        cuts = []
        for item in clips:
            if not isinstance(item, dict) or set(item) != {'shot', 'offset', 'frames'}:
                raise ValueError('每段填写 shot、offset、frames')
            shot = self.footage.shot(item['shot'])
            offset, n = item['offset'], item['frames']
            if (
                type(offset) not in (float, int)
                or not math.isfinite(offset)
                or offset < 0
                or type(n) is not int
                or not 5 <= n <= 90
                or offset + n / 30 > shot['end'] - shot['start'] + 1e-7
            ):
                raise ValueError('入点及帧数须落在原素材内，每段5至90帧')
            cuts.append((shot, offset, n))
        result = media.audition(self.s.root, self.config, cuts, stage)
        item = {
            'stage': stage,
            'clips': clips,
            'montage_frame_ranges_30fps': result['montage_frame_ranges_30fps'],
            'observation_id': result['observation_id'],
            'observation': result['observation'][:500],
        }
        self.s.put('auditions', (self.s.get('auditions', []) + [item])[-4:])
        return dict(result, clips=clips)

    def do_notes(self, text):
        self.s.put('notes', str(text)[-8000:])
        return {'saved': True}

    def do_skill(self, name):
        if name in experience.STAGES:
            active = self._context(name).get('skill')
            if active:
                return active
            if name == 'scene':
                return SKILLS['cast']
        return SKILLS[name]

    def do_reference(self):
        existing = self.s.get('reference')
        if existing:
            return existing
        source = self.manifest['reference']
        from faster_whisper import WhisperModel

        model = WhisperModel(
            self.config['asr_model_dir'],
            device='cpu',
            compute_type='int8',
            cpu_threads=2,
        )
        segments, _ = model.transcribe(
            source, language='zh', beam_size=3, vad_filter=True
        )
        value = {
            'seconds': media.duration(source),
            'transcript': [
                {'start': round(x.start, 2), 'end': round(x.end, 2), 'text': x.text}
                for x in segments
            ],
        }
        self.s.put('reference', value)
        return value

    def do_look(self, target, question, start=0, end=None, silent=False):
        if target == 'reference':
            path = Path(self.manifest['reference'])
            offset = 0
            limit = media.duration(path)
            masks = []
        elif target == 'preview':
            saved = self.s.get('preview')
            if not saved:
                raise ValueError('请先调用 preview')
            path = Path(saved['preview'])
            if sha256_file(path) != saved['preview_sha256']:
                raise ValueError('预览文件与渲染回执不符，请重新核对导出文件')
            offset = 0
            limit = saved['seconds']
            masks = []
        else:
            shot = self.footage.shot(target)
            path = Path(shot['source'])
            offset = shot['start']
            limit = shot['seconds']
            masks = shot['masks']
        start = float(start)
        end = min(limit, start + 60) if end is None else min(limit, float(end))
        if not 0 <= start < end or end - start > 60.01:
            raise ValueError(f'请选择 0 到 {limit:.2f} 之间、最长60秒的片段')
        if target=='preview':
            question += '。请以 JSON 回答 {"judgment":"observed 或 unknown","evidence":"能看到或听到的具体依据","answer":"回答原问题"}，证据不足请写 unknown。'
        result = media.view(
            self.s.root,
            self.config,
            path,
            offset + start,
            offset + end,
            question,
            masks,
            **({'silent': True} if silent else {}),
        )
        views = self.s.get('viewed', [])
        item = {
            'target': target,
            'start': start,
            'end': end,
            'answer': result['observation'][:2100],
            'id': result['observation_id'],
        }
        self.s.put(
            'viewed', ([x for x in views if x['id'] != item['id']] + [item])[-16:]
        )
        if target == 'preview':
            revision = saved['preview_sha256']
            prior = self.s.get('preview_review', {})
            rows = prior.get('ranges', []) if prior.get('version') == revision else []
            try:
                verdict=json.loads(result['observation'].strip().removeprefix('```json').removesuffix('```').strip())
            except ValueError:
                verdict={}
            confirmed=isinstance(verdict,dict) and verdict.get('judgment')=='observed' and identified(verdict.get('evidence')) and identified(verdict.get('answer'))
            receipt = {**item, 'silent': silent, 'source_offset_seconds': offset,
                       'status': 'observed' if confirmed else 'unknown',
                       'media': result.get('media', {})}
            if receipt['media'].get('has_audio') is False and not silent:
                receipt['status'] = 'missing_audio'
            rows = [r for r in rows if r['id'] != item['id']] + [receipt]
            gaps = missing_ranges(rows, limit)
            self.s.put('preview_review', {'version': revision, 'ranges': rows, 'unreviewed_seconds': gaps,
                                          'unreviewed_silent_seconds':missing_ranges(rows,limit,True)})
            self.s.put('viewed_preview_sha256', None if gaps else revision)
            result = {**result, 'received': receipt, 'unreviewed_seconds': gaps}
        if target == 'reference':
            reference_views = self.s.get('reference_views', [])
            if item['id'] not in reference_views:
                self.s.put('reference_views', reference_views + [item['id']])
        return result

    def do_story(self, card, main_goal=None, flexible=None, selection_brief=None):
        if not str(card).strip():
            raise ValueError('故事卡为空')
        views = self.s.get('reference_views', [])
        if not views:
            raise ValueError(
                '目前只有听写。用 look(target="reference", question=...) 看原始参考片，再结合画面写故事卡。'
            )
        if main_goal is not None and (
            not isinstance(main_goal, str) or not 0 < len(main_goal.strip()) <= 360
        ):
            raise ValueError('main_goal 请简短描述静音观众应看懂的主要变化')
        if flexible is not None and (
            not isinstance(flexible, list)
            or len(flexible) > 12
            or any(not isinstance(x, str) or not 0 < len(x) <= 160 for x in flexible)
        ):
            raise ValueError('flexible 请列出可替代的动作或道具')
        if selection_brief is not None:
            fields = ('place', 'performers', 'interaction')
            if not isinstance(selection_brief, dict) or set(selection_brief) != set(
                fields
            ):
                raise ValueError('重新配音的选材需求须给出场所、演员、互动三个字段')
            if any(
                not isinstance(v, str) or not 0 < len(v.strip()) <= 200
                for v in selection_brief.values()
            ):
                raise ValueError('每项选材需求须为 1 至 200 字')
        self.s.put('selection_brief', selection_brief)
        self.s.put('main_goal', main_goal)
        self.s.put('flexible', flexible or [])
        self.s.put('story_evidence', views)
        self.s.put('story', str(card))
        return {'saved': True, 'decision_context': self._context('scene')}

    def do_neighbors(self, scene_id):
        return self.footage.neighbors(scene_id)

    def do_inspect_motion(self, shot=None, shots=None):
        from concurrent.futures import ThreadPoolExecutor

        from omni_story.library.contracts import parse_model_json

        from .redub import motion_marks

        if (shot is None) == (shots is None):
            raise ValueError('请指定一个 shot 或一个 shots 数组')
        keys = [shot] if shot is not None else shots
        if (
            not isinstance(keys, list)
            or not 1 <= len(keys) <= 12
            or any(not isinstance(key, str) for key in keys)
        ):
            raise ValueError('一次选择 1 到 12 个镜头')
        keys = list(dict.fromkeys(keys))
        saved = self.s.get('motion', {})
        jobs = {}
        for key in keys:
            if saved.get(key, {}).get('proxy') == 'source':
                continue
            src = self.footage.shot(key)
            origin = (src['source'], src['start'], min(60.0, src['seconds']))
            jobs.setdefault(origin, []).append(key)
        root, config = self.s.root, self.config
        question = (
            '静音看原画。本段时间从0秒开始。先在pose描述地点、背景以及每个角色的相对位置、朝向和手上物品。'
            '按物件未动、开始移动、到位区分真正发生的动作。如镜头开始时人物已站好或手已举起，只记姿态。'
            '只报看得清的变化；画面本身的字幕、水印、遮挡、换镜不作为演员动作。'
            '只返回一个JSON对象 {"pose":"可见姿态和地点","changes":[{"before":0.0,"after":0.6,"what":"谁做了什么"}]}。'
            'before是动作前最后可辨的时刻，after是动作首次完成的时刻，单位秒。最多三处；无变化时changes为空数组。'
        )

        def observe(origin):
            source, start, seconds = origin
            # Editorial overlays can hide hands or appear to move. The evidence
            # used to time a cut must come from the unaltered source picture.
            result = media.view(
                root, config, Path(source), start, start + seconds, question
            )
            item = {'proxy': 'source', 'observation_id': result['observation_id']}
            try:
                data = parse_model_json(result['observation'])
                item.update(
                    pose=data['pose'],
                    marks=motion_marks(data, seconds, result['observation_id']),
                )
            except (ValueError, KeyError, TypeError):
                item.update(
                    pose=result['observation'][:600], marks=[], timing_unavailable=True
                )
            return item

        if jobs:
            with ThreadPoolExecutor(max_workers=min(2, len(jobs))) as pool:
                for origin, item in zip(jobs, pool.map(observe, jobs)):
                    for key in jobs[origin]:
                        saved[key] = {'shot': key, **item}
            self.s.put('motion', saved)
        return saved[shot] if shot is not None else {key: saved[key] for key in keys}

    def do_search(self, query):
        return self.footage.search(query)

    def do_scene(self, scene_id, page=1, stage=None):
        stage = (
            ('dialogue' if self.s.get('edit') else 'scene') if stage is None else stage
        )
        if stage not in experience.STAGES:
            raise ValueError('stage 须为 scene 或 dialogue')
        snap = self.s.get('experience')
        if not snap:
            return self.footage.scene(scene_id, page)
        result = self.footage.scene(
            scene_id, page, lambda shot: experience.shot_facts(snap, shot)
        )
        self._offer(
            f['ref'] for row in result['shots'] for f in row.get('experience', [])
        )
        result['decision_context'] = self._context(stage)
        return result

    def do_recall(self, observation_id):
        if (
            not isinstance(observation_id, str)
            or len(observation_id) != 64
            or any(c not in '0123456789abcdef' for c in observation_id)
        ):
            raise ValueError('请输入观察编号')
        path = self.s.root / 'vision' / observation_id / 'received.json'
        if not path.is_file():
            raise ValueError('该次运行中没有此观察记录')
        return json.loads(path.read_text())

    def do_lock_redub(
        self, cast, lines=None, reason='', gap='', evidence=None, cuts=None
    ):
        from .redub import fit_to_recording, resolve_timeline

        clock = self.s.get('redub_clock')
        if not clock:
            raise ValueError('请先绑定固定配音及其逐句帧数')
        if (cuts is None) == (lines is None):
            raise ValueError('请提交 cuts（逐刀句号）或 lines（逐句数组）其中一种')
        if cuts is not None:
            if not isinstance(cuts, list):
                raise ValueError('cuts 应为按时间排列的镜头列表')
            lines = [[] for _ in clock['lines']]
            previous = 1
            for cut in cuts:
                if not isinstance(cut, dict):
                    raise TypeError('每刀须填 line、shot、focus、position')
                number = cut.get('line')
                if type(number) is not int or not previous <= number <= len(lines):
                    raise ValueError('line 须为按顺序的录音句号')
                previous = number
                lines[number - 1].append({k: v for k, v in cut.items() if k != 'line'})
        rows = self.s.db.execute(
            "SELECT result FROM events WHERE tool='scene' AND status='done'"
        )
        shots = {c['shot']: c for (data,) in rows for c in json.loads(data)['shots']}
        for key, observed in self.s.get('motion', {}).items():
            if key in shots:
                shots[key]['marks'] = observed['marks']
        lines = fit_to_recording(lines, clock['lines'], shots)
        timeline = resolve_timeline(
            {'cast': cast, 'lines': lines}, clock['lines'], shots
        )
        if self.s.get('redub_timeline'):
            if (
                self.s.get('redub_timeline') == timeline
                and self.s.get('redub_cast') == cast
            ):
                return {'saved': True, 'frames': timeline[-1]['end_frame']}
            raise ValueError('这份配音已有锁定时间线')
        self.do_decide('scene', str(cast), reason, pending=gap, evidence=evidence)
        self.s.put('redub_cast', cast)
        self.s.put('redub_timeline', timeline)
        return {'saved': True, 'frames': timeline[-1]['end_frame']}

    def do_lines(self, start, lines, cast=None):
        previous = self.s.get('edit') or {'cast': {}, 'lines': []}
        rows = previous['lines']
        start = int(start)
        if not 1 <= start <= len(rows) + 1:
            raise ValueError(f'当前有{len(rows)}句，可从第1至{len(rows) + 1}句写入')
        if isinstance(lines, str):
            lines = json.loads(lines)
        if not isinstance(lines, list) or not lines:
            raise ValueError('请提交一组新台词')
        cast = (
            cast
            if cast is not None
            else [dict(role=role, **value) for role, value in previous['cast'].items()]
        )
        result = self.do_edit(
            cast, rows[: start - 1] + lines + rows[start - 1 + len(lines) :]
        )
        return dict(result, next_line=result['lines'] + 1)

    def do_recut(self, changes):
        previous = self.s.get('edit')
        if not previous or not isinstance(changes, list) or not changes:
            raise ValueError('请对已有剪辑提交至少一条换镜')
        rows = list(previous['lines'])
        changed = set()
        for item in changes:
            if not isinstance(item, dict) or set(item) - {
                'line',
                'shots',
                'offsets',
                'focus',
            }:
                raise ValueError('换镜只接受 line、shots、offsets、focus')
            line = item.get('line')
            if (
                type(line) is not int
                or not 1 <= line <= len(rows)
                or line in changed
                or not item.get('shots')
            ):
                raise ValueError('句号须有效、不重复，每句须有镜头')
            row = rows[line - 1]
            rows[line - 1] = {
                'role': row['role'],
                'text': row['text'],
                **{k: v for k, v in item.items() if k != 'line'},
            }
            changed.add(line)
        speech = self.s.get('speech')
        cast = [
            dict(role=role, **binding) for role, binding in previous['cast'].items()
        ]
        self.do_edit(cast, rows)
        if speech:
            self.s.put('speech', speech)
        return {'saved_lines': sorted(changed), 'dubbed': bool(speech)}

    def do_edit(self, cast, lines):
        if self.s.get('redub_clock'):
            raise ValueError('当前配音已固定，请用 lock_redub 按句选择画面')
        if not self.s.get('story_evidence'):
            raise ValueError(
                '请用 look 观看原参考影像，再调用 story 记录有画面依据的故事卡；之前的检索结果可以沿用。'
            )
        if isinstance(cast, str):
            cast = json.loads(cast)
        if isinstance(lines, str):
            lines = json.loads(lines)
        if (
            not isinstance(cast, list)
            or not cast
            or not isinstance(lines, list)
            or not lines
        ):
            raise ValueError('cast 和 lines 都须是非空列表')
        bindings = {}
        selected = {}

        def select(key):
            if key not in selected:
                selected[key] = self.footage.shot(key)
            return selected[key]

        for b in cast:
            role = b['role']
            if (
                not role
                or role in bindings
                or not b['actor']
                or b['voice'] not in {'Ethan', 'Moon', 'Kai', 'Cherry', 'Serena'}
            ):
                raise ValueError('请为每个角色指定唯一绑定和可用音色')
            binding = {'actor': b['actor'], 'voice': b['voice']}
            if b.get('sample'):
                shot = select(b['sample'])
                if (
                    not 3 <= shot['seconds'] <= 8
                    or binding['actor'] not in shot['people']
                ):
                    raise ValueError(
                        '音色样本须为登记演员在场、3至8秒的独立原声镜头；找不到时可只填预设音色'
                    )
                binding['sample'] = b['sample']
            bindings[role] = binding
        normalized = []
        picture_errors = []
        for i, row in enumerate(lines, 1):
            txt = row['text'].strip()
            keys = row['shots'] if isinstance(row['shots'], list) else [row['shots']]
            if row['role'] not in bindings or not txt or not keys:
                raise ValueError(f'第{i}句缺少角色、台词或镜头')
            if any(c in txt for c in ('{', '}', '\\', '\n', '\r')):
                raise ValueError(f'第{i}句字幕请使用单行纯文本')
            for k in keys:
                select(k)
            item = {'text': txt, 'role': row['role'], 'shots': keys}
            if 'focus' in row:
                focus = row['focus']
                if (
                    not isinstance(focus, list)
                    or len(focus) != len(keys)
                    or any(
                        not isinstance(role, str)
                        or (role != '@action' and role not in bindings)
                        for role in focus
                    )
                ):
                    picture_errors.append(
                        f'第{i}句 focus 须有 {len(keys)} 项，填角色名 {list(bindings)} 或 @action'
                    )
                item['focus'] = focus
            if 'offsets' in row:
                offsets = row['offsets']
                if not isinstance(offsets, list) or len(offsets) != len(keys):
                    picture_errors.append(
                        f'第{i}句 offsets 须有 {len(keys)} 个段内起点，只填起点秒数'
                    )
                    offsets = []
                for key, offset in zip(keys, offsets):
                    shot = selected[key]
                    if (
                        type(offset) not in (int, float)
                        or not math.isfinite(offset)
                        or not 0 <= offset <= shot['end'] - shot['start'] - 1 / 30
                    ):
                        picture_errors.append(
                            f'第{i}句镜头 {key} 的入点须在素材范围内，并留下至少一帧'
                        )
                if any(offsets):
                    item['offsets'] = offsets
            normalized.append(item)
        if picture_errors:
            raise ValueError('；'.join(picture_errors))
        edit = {'cast': bindings, 'lines': normalized}
        if self.s.get('edit') != edit or self.s.get('selection') != selected:
            self.s.put('edit', edit)
            self.s.put('selection', selected)
            for key in ['speech', 'preview']:
                self.s.put(key, None)
        return {'lines': len(normalized), 'cast': bindings}

    def _inputs(self):
        edit = self.s.get('edit')
        if not edit:
            raise ValueError('请先保存 edit')
        selected = self.s.get('selection')
        if selected is not None:
            return edit, selected
        ids = {key for row in edit['lines'] for key in row['shots']}
        ids.update(b['sample'] for b in edit['cast'].values() if b.get('sample'))
        return edit, {key: self.footage.shot(key) for key in ids}

    def do_dub(self):
        clock = self.s.get('redub_clock')
        if clock:
            return [
                {'line': row['line'], 'seconds': row['frames'] / 30}
                for row in clock['lines']
            ]
        speech = self.s.get('speech')
        if not speech:
            speech = media.dub_lines(self.s.root, *self._inputs())
            self.s.put('speech', speech)
        return [
            {'line': i, 'seconds': round(s['seconds'], 2), 'role': s['role']}
            for i, s in enumerate(speech, 1)
        ]

    def do_preview(self):
        if self.s.get('redub_clock'):
            from .redub import render_locked

            result = render_locked(self.s, self.footage)
            self.s.put('preview', result)
            return result
        if not self.s.get('speech'):
            raise ValueError('先调用 dub，确认真实配音时长')
        edit, shots = self._inputs()
        speech = self.s.get('speech')
        result = dict(
            media.render(self.s.root, edit, shots, speech),
            adjacent_source_replays=media.adjacent_source_replays(edit, shots, speech),
        )
        self.s.put('preview', result)
        return result

    def do_review_cast(
        self, start_line, end_line, appearance_only=False, include_focus=True
    ):
        preview = self.s.get('preview')
        speech = self.s.get('speech')
        if not preview or not speech:
            raise ValueError('请先生成当前剪辑的预览')
        edit = self.s.get('edit')
        if not (
            type(start_line) is int
            and type(end_line) is int
            and 1 <= start_line <= end_line <= len(speech)
        ):
            raise ValueError(f'请指定 1 到 {len(speech)} 之间的连续句号')
        frames = media.line_frames(speech)
        start = sum(frames[: start_line - 1])
        length = sum(frames[start_line - 1 : end_line])
        if length > 60 * 30:
            raise ValueError('请缩小复查范围到60秒内')
        cue = []
        clock = 0
        for i in range(start_line - 1, end_line):
            row = edit['lines'][i]
            cue.append(
                [
                    i + 1,
                    round(clock / 30, 2),
                    round((clock + frames[i]) / 30, 2),
                    row['role'],
                    row['text'],
                ]
            )
            clock += frames[i]
        if appearance_only:
            question = (
                '只观察外观，不按对白推断。按下列各时段分别描述画面左侧和右侧人物的颜色、耳形、'
                '朝向与手上动作。部分身体在边缘也记录，看不清请说明。按时间指出两侧分别有无换人，'
                '列出可见的变化依据。时段（编号、起止秒）：'
                + json.dumps([row[:3] for row in cue])
            )
        else:
            cast = {}
            for role, binding in edit['cast'].items():
                actor = binding['actor']
                cast[role] = (
                    self.footage.people.get(actor, {}).get('appearance') or actor
                )
            question = (
                '逐句独立复核这段实际剪入的画面。先观察每句前景角色、对手外观、动作是否重播，'
                '再对照配音角色。听者反应、同框、背影或画外音可以成立。'
                '逐句写出实际可见外观和动作，再按相邻句报告观众会误认谁，指出句号与画面依据。'
                '能分清的说清理由，看不清的记未判定。'
                '选角外观：'
                + json.dumps(cast, ensure_ascii=False)
                + '。以下是句号、片段内起止秒、配音角色和字幕：'
                + json.dumps(cue, ensure_ascii=False)
            )
            intentions = []
            clock = 0
            for i in range(start_line - 1, end_line):
                row = edit['lines'][i]
                for j, subject in enumerate(row.get('focus', [])):
                    cut_start = clock + round(j * frames[i] / len(row['shots']))
                    cut_end = clock + round((j + 1) * frames[i] / len(row['shots']))
                    intentions.append(
                        [
                            i + 1,
                            round(cut_start / 30, 2),
                            round(cut_end / 30, 2),
                            subject,
                        ]
                    )
                clock += frames[i]
            if intentions and include_focus:
                question += (
                    '。剪辑师已指定以下画面主体（句号、起止秒、角色，@action 表示动作或物件）。'
                    '观察实际画面，逐项报告是否拍到指定主体；指定说话者的镜头要能辨认本人。'
                    + json.dumps(intentions, ensure_ascii=False)
                )
        result = self.do_look('preview', question, start / 30, (start + length) / 30)
        return dict(
            result,
            lines=[start_line, end_line],
            preview_sha256=preview['preview_sha256'],
        )

    def do_finish(self, reason, status='complete'):
        result = self.s.get('final') or self.s.get('preview')
        if (
            not result
            or not result['full_decode']
            or sha256_file(result['path']) != result['sha256']
        ):
            raise ValueError('需要当前剪辑已成功渲染的预览')
        if not self.s.get('final'):
            if not reason.strip():
                raise ValueError('需要说明交付依据或尚存缺口')
            review=self.s.get('preview_review', {})
            key='unreviewed_silent_seconds' if status=='silent_reviewed' else 'unreviewed_seconds'
            if status!='incomplete' and (review.get('version') != result.get('preview_sha256') or review.get(key,[None]) or not result.get('preview_sha256')):
                raise ValueError('请用 look 或 review_cast 观看当前版本的预览再交付')
            result = dict(result, reason=reason, status=status, review=review)
            self.s.put('final', result)
        return result
