"""A single function-calling conversation for a fixed-audio comparison."""

import argparse
import json
import os
from copy import deepcopy
from pathlib import Path

from omni_story.agent.orchestrator import bind
from omni_story.agent.redub import bind_recording
from omni_story.agent.session import Session, encode
from omni_story.agent.tools import Tools
from omni_story.library.opencode_provider import opencode_configuration
from omni_story.library.question_first import http_post
from omni_story.library.state import write_json


def conversation(session, server, brief, catalog, clock):
    settings = json.loads(server.read_text())
    provider = opencode_configuration(settings['mcp_package_root'], session.root)
    url = (
        provider['provider']['zhipuai-coding-plan']['options']['baseURL']
        + '/chat/completions'
    )
    api = Tools(session)
    available = {'search', 'scene', 'audition', 'lock_redub'}
    functions = {
        row['name']: row for row in api.descriptions() if row['name'] in available
    }
    roles = list(dict.fromkeys(row['role'] for row in clock['lines']))
    lock = deepcopy(functions['lock_redub'])
    functions['lock_redub'] = lock
    lock['description'] = (
        '锁定整片。cuts按时间给每个镜头的句号、shot、画面主体、段内相对位置，不用算帧数。同一句可以给两三刀。'
    )
    props = lock['inputSchema']['properties']
    props.pop('lines')
    props['cast'] = {
        'type': 'object',
        'properties': {r: {'type': 'string'} for r in roles},
        'required': roles,
    }
    props['cuts']['items']['properties']['focus'] = {
        'type': 'string',
        'enum': roles + ['双人', '货品'],
    }
    lock['inputSchema']['required'].append('cuts')
    functions['catalog'] = {
        'name': 'catalog',
        'description': '按页读所有场景的地点和动作。可选第1或第2页。',
        'inputSchema': {
            'type': 'object',
            'properties': {'page': {'type': 'integer'}},
            'required': ['page'],
        },
    }
    tools = [
        {
            'type': 'function',
            'function': {
                'name': v['name'],
                'description': v['description'],
                'parameters': v['inputSchema'],
            },
        }
        for v in functions.values()
    ]
    messages = [
        {
            'role': 'system',
            'content': '你是一个通过工具挑选动画、剪成中文配音短片的助手。用真实工具完成用户任务。',
        },
        {
            'role': 'user',
            'content': '请从整座素材库自己选合适场景，让同一对演员承接这段固定配音。'
            '场所要合适，最好有来有回。原剧情、原对白和情绪可以不同。可以比较几个候选并试看原镜。一旦找到能交片的同一对人，就锁片。'
            '用 lock_redub 交全片。cuts 是扁平数组，每刀填 line、shot、focus、position。例如第1句可给顾客一刀再给听者一刀。focus 只写角色名、双人或货品；position 0~100。'
            '场面需求 '
            + encode(brief)
            + '。录音的句号、说者和帧数 '
            + encode([[x['line'], x['role'], x['frames']] for x in clock['lines']]),
        },
    ]
    folder = session.root / 'simple'
    folder.mkdir(exist_ok=True)
    with session.db:
        if not session.get('selection_brief'):
            session.put('selection_brief', brief)
    key = os.environ['Z_AI_API_KEY']
    for turn in range(25):
        if turn == 18:
            messages.append(
                {
                    'role': 'user',
                    'content': '优先完成剪辑。已有合适素材时，请直接用 lock_redub 提交。',
                }
            )
        request = {
            'model': 'glm-5.3-flash',
            'messages': messages,
            'tools': tools,
            'tool_choice': 'auto',
            'temperature': 0.2,
            'thinking': {'type': 'disabled'},
            'max_tokens': 4800,
        }
        write_json(folder / f'request-{turn:02}.json', request)
        reply = http_post(
            url,
            {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
            request,
        )
        write_json(folder / f'response-{turn:02}.json', reply)
        message = reply['choices'][0]['message']
        calls = message.get('tool_calls') or []
        messages.append(
            {k: v for k, v in message.items() if k in {'role', 'content', 'tool_calls'}}
        )
        if not calls:
            messages.append({'role': 'user', 'content': '请用工具保存实际剪辑表。'})
            continue
        for call in calls:
            name = call['function']['name']
            try:
                args = json.loads(call['function']['arguments'])
                if name == 'catalog':
                    if args['page'] not in (1, 2):
                        raise ValueError('目录共两页')
                    result = {'page': args['page'], 'rows': catalog[args['page'] - 1]}
                elif name in available:
                    if name == 'audition' and len(session.get('auditions', [])) >= 2:
                        raise ValueError('本次对照共两次视觉试剪，请用已获得的结果决定')
                    result = api.call(name, args)
                else:
                    raise ValueError('未知工具')
            except (KeyError, ValueError, TypeError) as error:
                result = {'error': str(error)}
            messages.append(
                {'role': 'tool', 'tool_call_id': call['id'], 'content': encode(result)}
            )
            if name == 'lock_redub' and result.get('saved'):
                return api.call('preview', {})
    raise RuntimeError('简单 Agent 在本次调用上限内未提交时间线')


def main():
    parser = argparse.ArgumentParser()
    for name in (
        'run',
        'reference',
        'library',
        'server',
        'audio',
        'clock',
        'brief',
        'catalog',
    ):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()

    def read(p):
        return json.loads(p.read_text())

    with Session(args.run) as session:
        bind(
            session,
            args.reference,
            args.library,
            args.server,
            memory=False,
            skill_track='baseline',
        )
        clock = read(args.clock)
        bind_recording(session, clock, args.audio)
        if session.get('redub_timeline'):
            preview = Tools(session).call('preview', {})
        else:
            preview = conversation(
                session, args.server, read(args.brief), read(args.catalog), clock
            )
        write_json(session.root / 'simple-result.json', preview)


if __name__ == '__main__':
    main()
