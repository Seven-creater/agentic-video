"""Replay a frozen dialogue choice through MCP with a fixed shot pool and audition budget."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from omni_story.agent.metrics import summarize
from omni_story.agent.orchestrator import bind, configuration
from omni_story.agent.server import reply
from omni_story.agent.session import Session, encode
from omni_story.agent.tools import Tools

ALLOW = ('state', 'scene', 'skill', 'audition', 'lines', 'decide')


class TrialTools:
    def __init__(self, session, case):
        self.tools = Tools(session)
        self.session = session
        self.case = case

    def descriptions(self):
        return [s for s in self.tools.descriptions() if s['name'] in ALLOW]

    def call(self, name, args, received_at=None):
        if name not in ALLOW:
            raise ValueError('当前实验使用固定素材范围')
        scenes = self.case['scenes']
        if name == 'scene' and args.get('scene_id') not in scenes:
            raise ValueError('场景超出冻结候选')
        if name == 'audition':
            if self.session.get('auditions'):
                raise ValueError('已完成一次试剪，可从 state 恢复结果')
            cuts = args.get('clips', [])
            if (
                args.get('stage') != 'dialogue'
                or any(c['shot'].split(':')[0] not in scenes for c in cuts)
                or sum(c['frames'] for c in cuts) > self.case['audition_frames']
            ):
                raise ValueError('试剪超出本次素材或帧数预算')
        if name == 'lines':
            if not self.session.get('auditions'):
                raise ValueError('先按相同预算看一次实际试剪')
            lines = args.get('lines', [])
            if (
                args.get('start') != 1
                or len(lines) != len(self.case['lines'])
                or 'cast' in args
            ):
                raise ValueError('用一次 lines 保存固定的全部台词，沿用本片选角')
            for row, expected in zip(lines, self.case['lines']):
                if (
                    row['text'] != expected['text']
                    or row['role'] != expected['role']
                    or len(row['shots']) != 1
                    or row['shots'][0].split(':')[0] not in scenes
                ):
                    raise ValueError('保留归档台词，每句只选一个固定池镜头')
                shot = self.tools.footage.shot(row['shots'][0])
                if (
                    row.get('offsets', [0])[0] + expected['frames'] / 30
                    > shot['end'] - shot['start'] + 1e-7
                ):
                    raise ValueError('选段剩余时长不足')
        return self.tools.call(name, args, received_at)


def serve(session, case):
    tools = TrialTools(session, case)
    for line in sys.stdin:
        req = json.loads(line)
        if req.get('id') is not None:
            print(encode(dict(jsonrpc='2.0', **reply(req, tools, None))), flush=True)


def trial(path, case, group):
    memory, track = {
        'base': (False, 'baseline'),
        'memory': (True, 'baseline'),
        'skill': (False, 'candidate'),
        'both': (True, 'candidate'),
    }[group]
    with Session(path) as session:
        mf = bind(
            session,
            *(Path(case[k]) for k in ('reference', 'library', 'server')),
            store=Path(case['store']),
            memory=memory,
            skill_track=track,
        )

        def complete():
            return bool(
                (session.get('edit') or {}).get('lines')
                and session.get('decisions', {}).get('dialogue')
            )

        result_file = path / 'result.json'
        if complete() and result_file.exists():
            saved = json.loads(result_file.read_text())
            if (
                saved['group'] != group
                or saved['lines'] != session.get('edit')['lines']
                or saved['decisions'] != session.get('decisions')
            ):
                raise ValueError('交付回执与原试验账本不同')
            return

        tools = Tools(session)
        if not session.get('story'):
            with Session(case['seed']) as seed:
                if seed.get('manifest')['reference_sha256'] != mf[
                    'reference_sha256'
                ] or not seed.get('reference_views'):
                    raise ValueError('参考片与已看片回执不符')
                for obs in seed.get('reference_views'):
                    shutil.copytree(
                        seed.root / 'vision' / obs,
                        path / 'vision' / obs,
                        dirs_exist_ok=True,
                    )
                with session.db:
                    session.put('reference_views', seed.get('reference_views'))
                    session.put('edit', {'cast': case['cast'], 'lines': []})
            tools.call('story', {'card': case['story'], 'main_goal': case['goal']})
        cfgfile = Path(case['server'])
        settings = json.loads(cfgfile.read_text())
        cfg = configuration(settings, session)
        perms = {'*': 'deny', **{'film_' + n: 'allow' for n in ALLOW}}
        cfg.update(permission=perms)
        cfg['agent']['editor'].update(
            permission=perms,
            steps=9,
            prompt='你是动画对白剪辑师。按用户要求使用工具保存真实决定。',
        )
        cfg['mcp']['film']['command'] = [
            sys.executable,
            str(Path(__file__).resolve()),
            '--worker',
            str(path),
        ]
        ctx = tools.call('state', {})['decision_context']
        prompt = (
            '给归档中的两个正面对白各选一个源段和入点。角色和配音固定。先用 film_scene 查看给定场景的全部候选。'
            '用一次 film_audition 查看自己选择的1至3段实片，总帧数不超过给定上限。'
            '按本人发言、场景连贯程度选择。用一次 film_lines(start=1,lines=...) 写入所有行，每行原角色和原文，'
            '一个源编号，可选 offsets=[入点秒]。沿用选角，不发 cast。再用 film_decide(stage="dialogue") '
            '记录实际选段、依据、未确认处；如采用过回执或经验，evidence 引用实际看过的编号。完成即结束。'
            '\n目标与阶段上下文：'
            + encode(ctx)
            + '\n本片选角：'
            + encode(case['cast'])
            + '\n给定场景：'
            + encode(case['scenes'])
            + '\n试剪总帧数上限：'
            + str(case['audition_frames'])
            + '\n台词、所需画面帧数和实际发声位置（30fps）：'
            + encode(case['lines'])
        )
        env = dict(
            os.environ,
            OPENCODE_CONFIG_CONTENT=json.dumps(cfg),
            XDG_DATA_HOME=str(path / 'opencode_data'),
            Z_AI_API_KEY=json.loads(cfgfile.with_name('credentials.json').read_text())[
                'Z_AI_API_KEY'
            ],
        )

        if not complete():
            attempt = len(list(path.glob('agent-*.jsonl'))) + 1
            if attempt > 1:
                prompt += '\n这是断点续跑。先查看 film_state。复用已完成的试剪；若已有完整选段，仅补交决定。'
            with (path / f'agent-{attempt}.jsonl').open('wb') as log:
                child = subprocess.run(
                    [
                        settings['opencode_executable'],
                        'run',
                        '--pure',
                        '--format',
                        'json',
                        '--agent',
                        'editor',
                        '--model',
                        cfg['model'],
                        prompt,
                    ],
                    env=env,
                    cwd=path,
                    stdout=log,
                    stderr=log,
                    timeout=720,
                    check=False,
                )
            if child.returncode or not complete():
                raise RuntimeError(f'模型未完成两项工具提交，原账本在 {path}')
        result = {
            'model': cfg['model'],
            'prompt': prompt,
            'context': ctx,
            'group': group,
            'lines': session.get('edit')['lines'],
            'decisions': session.get('decisions'),
            'auditions': session.get('auditions'),
            'metrics': summarize(session),
        }
        tmp = result_file.with_suffix('.tmp')
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        tmp.replace(result_file)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--worker', type=Path)
    p.add_argument('--case', type=Path)
    p.add_argument('--run', type=Path)
    p.add_argument('--group', choices=['base', 'memory', 'skill', 'both'])
    args = p.parse_args()
    if args.worker:
        with Session(args.worker) as worker:
            serve(worker, json.loads((args.worker / 'case.json').read_text()))
    else:
        path = args.run.resolve()
        path.mkdir(exist_ok=True, parents=True)
        case = json.loads(args.case.read_text())
        cfg = path / 'case.json'
        if cfg.exists() and json.loads(cfg.read_text()) != case:
            raise ValueError('续跑的对照任务已发生变化')
        cfg.write_text(encode(case))
        trial(path, case, args.group)
