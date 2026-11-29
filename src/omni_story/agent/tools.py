import json
from functools import cached_property
from pathlib import Path

from omni_story.library.media import sha256_file

from . import media
from .footage import Footage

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
        'properties': {'role': STRING, 'text': STRING, 'shots': STRINGS},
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
        {'target': STRING, 'question': STRING, 'start': NUMBER, 'end': NUMBER},
        ['target', 'question'],
    ),
    'story': (
        '记录你从原片看出的角色、对白作用、事件递进、要保留的结尾。',
        {'card': STRING},
        ['card'],
    ),
    'search': (
        '用简短中文关键词检索动画全库。可多次查询空间关系、动作、人数和地点。',
        {'query': STRING},
        ['query'],
    ),
    'scene': (
        '查看场景内能实际剪的 shot 编号、人物、动作、口型与时长。每页12条。',
        {'scene_id': STRING, 'page': {'type': 'integer'}},
        ['scene_id'],
    ),
    'edit': (
        '保存或整体替换剪辑。cast 每个角色填 role、actor（场内人物编号或具体外观）、voice（Ethan/Moon/Kai/Cherry/Serena）。若找到3~8秒独立原声，sample 填其 shot 编号用于角色音色。lines 依次填 role、中文短台词、shots（一个或多个完整编号，可用听者反应）。每句按配音实际时长平分给所选镜头，短镜头尾帧延续。',
        {'cast': CAST, 'lines': LINES},
        ['cast', 'lines'],
    ),
    'lines': (
        '分段保存台词和剪点。start 为一开始的行号，同一行号重放只覆盖对应行。已有 cast 可省略，首次可填 cast 和前几句。返回下一行号。',
        {'start': {'type': 'integer'}, 'cast': CAST, 'lines': LINES},
        ['start', 'lines'],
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
    'finish': ('导出当前已预览版本，记录选择理由。', {'reason': STRING}, ['reason']),
    'skill': (
        '读取按需剪辑经验。name选 reference、cast、cut、dialogue、review。',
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

    def call(self, name, args):
        if name not in SPECS or not isinstance(args, dict):
            raise ValueError('未知工具或无效参数')
        _, props, required = SPECS[name]
        missing = [key for key in required if key not in args]
        if missing:
            raise ValueError('缺少 ' + ', '.join(missing))
        args = {k: v for k, v in args.items() if k in props}

        def execute():
            if self.s.get('final') and name not in ('state', 'finish', 'skill'):
                raise ValueError('此片已导出；state 可查询交付回执')
            return getattr(self, 'do_' + name)(**args)

        return self.s.call(name, args, execute)

    def do_state(self):
        keys = ['story', 'notes', 'edit', 'preview', 'final']
        explored = self.s.db.execute(
            "SELECT args FROM events WHERE tool='scene' AND status='done' ORDER BY id"
        ).fetchall()
        return {
            **{k: self.s.get(k) for k in keys},
            'dubbed': bool(self.s.get('speech')),
            'recent': self.s.recent(),
            'seen_scenes': list(
                dict.fromkeys(json.loads(row[0])['scene_id'] for row in explored)
            ),
            'observations': [
                {'target': v['target'], 'id': v['id'], 'summary': v['answer'][:160]}
                for v in self.s.get('viewed', [])
            ],
        }

    def do_notes(self, text):
        self.s.put('notes', str(text)[-8000:])
        return {'saved': True}

    def do_skill(self, name):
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

    def do_look(self, target, question, start=0, end=None):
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
        result = media.view(
            self.s.root,
            self.config,
            path,
            offset + start,
            offset + end,
            question,
            masks,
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
        if target == 'reference':
            reference_views = self.s.get('reference_views', [])
            if item['id'] not in reference_views:
                self.s.put('reference_views', reference_views + [item['id']])
        return result

    def do_story(self, card):
        if not str(card).strip():
            raise ValueError('故事卡为空')
        views = self.s.get('reference_views', [])
        if not views:
            raise ValueError(
                '目前只有听写。用 look(target="reference", question=...) 看原始参考片，再结合画面写故事卡。'
            )
        self.s.put('story_evidence', views)
        self.s.put('story', str(card))
        return {'saved': True}

    def do_search(self, query):
        return self.footage.search(query)

    def do_scene(self, scene_id, page=1):
        return self.footage.scene(scene_id, page)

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

    def do_edit(self, cast, lines):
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
        for i, row in enumerate(lines, 1):
            txt = row['text'].strip()
            keys = row['shots'] if isinstance(row['shots'], list) else [row['shots']]
            if row['role'] not in bindings or not txt or not keys:
                raise ValueError(f'第{i}句缺少角色、台词或镜头')
            if any(c in txt for c in ('{', '}', '\\', '\n', '\r')):
                raise ValueError(f'第{i}句字幕请使用单行纯文本')
            for k in keys:
                select(k)
            normalized.append({'text': txt, 'role': row['role'], 'shots': keys})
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
        speech = self.s.get('speech')
        if not speech:
            speech = media.dub_lines(self.s.root, *self._inputs())
            self.s.put('speech', speech)
        return [
            {'line': i, 'seconds': round(s['seconds'], 2), 'role': s['role']}
            for i, s in enumerate(speech, 1)
        ]

    def do_preview(self):
        if not self.s.get('speech'):
            raise ValueError('先调用 dub，确认真实配音时长')
        result = media.render(self.s.root, *self._inputs(), self.s.get('speech'))
        self.s.put('preview', result)
        return result

    def do_finish(self, reason):
        result = self.s.get('final') or self.s.get('preview')
        if (
            not result
            or not result['full_decode']
            or sha256_file(result['path']) != result['sha256']
        ):
            raise ValueError('需要当前剪辑已成功渲染的预览')
        if not self.s.get('final'):
            result = dict(result, reason=reason)
            self.s.put('final', result)
        return result
