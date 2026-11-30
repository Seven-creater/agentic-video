"""Whole-library picture planning for an existing voice track and reference brief."""

import argparse
import json
import math
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError

from omni_story.library.contracts import parse_model_json
from omni_story.library.opencode_provider import opencode_configuration
from omni_story.library.question_first import http_post
from omni_story.library.state import write_json

from .orchestrator import bind
from .redub import bind_recording
from .session import Session, digest, encode
from .tools import Tools


def read(path):
    return json.loads(Path(path).read_text())


def request_tools(client, folder, key, messages, tools):
    payload = dict(model=client.model,messages=messages,tools=tools,
                   tool_choice='auto',temperature=0.2,max_tokens=1800,thinking={'type':'disabled'})
    receipt = folder/(key+'.json')
    stamp = receipt.with_suffix('.sent')
    request = digest(payload)
    if receipt.exists():
        if read(stamp)['request'] != request:
            raise RuntimeError('Payload changed during replay')
        return read(receipt)
    try:
        with stamp.open('x') as f:
            json.dump({'request':request},f)
    except FileExistsError:
        raise RuntimeError(f'Unknown provider outcome, check {stamp}')
    try:
        reply = http_post(client.url,{'Authorization':'Bearer '+client.key,'Content-Type':'application/json'},payload)
    except HTTPError as e:
        reply={'error':{'code':e.code}}
    for c in reply.get('choices',[]):
        c.get('message',{}).pop('reasoning_content',None)
    write_json(receipt,reply)
    return reply


class Decisions:
    """Reuse accepted decisions for identical inputs and revalidate on every read."""

    def __init__(self, root, server):
        self.root = root / 'decisions'
        self.root.mkdir(exist_ok=True)
        config = read(server)
        provider = opencode_configuration(config['mcp_package_root'], root)['provider'][
            'zhipuai-coding-plan'
        ]
        self.url = provider['options']['baseURL'].rstrip('/') + '/chat/completions'
        self.key = (
            os.environ.get('Z_AI_API_KEY')
            or read(server.with_name('credentials.json'))['Z_AI_API_KEY']
        )
        self.model = 'glm-5.3-flash'

    def ask(self, stage, task, inputs, validate, budget=4500):
        messages = [{'role': 'user', 'content': task + '\n' + encode(inputs)}]
        folder = self.root / (stage + '-' + digest([self.model, messages])[:16])
        folder.mkdir(exist_ok=True)
        accepted = folder / 'accepted.json'
        if accepted.is_file():
            return validate(read(accepted))
        write_json(folder / 'input.json', messages)
        for attempt in range(5):
            receipt = folder / f'provider-{attempt}.json'
            submitted = folder / f'submitted-{attempt}.json'
            network = folder / f'network-{attempt}.json'
            if not receipt.exists():
                if submitted.exists():
                    if network.exists() and read(network).get('status') == 429:
                        continue
                    raise RuntimeError(
                        f'{stage}: 已发送但没有可用结果，请核对第 {attempt + 1} 次调用的回执'
                    )
                started = time.time()
                write_json(
                    submitted,
                    {
                        'started_at': started,
                        'request_sha256': digest([self.model, messages, budget]),
                    },
                )
                try:
                    response = http_post(
                        self.url,
                        {
                            'Authorization': 'Bearer ' + self.key,
                            'Content-Type': 'application/json',
                        },
                        {
                            'model': self.model,
                            'messages': messages,
                            'temperature': 0.2,
                            'max_tokens': budget,
                            'thinking': {'type': 'disabled'},
                            'response_format': {'type': 'json_object'},
                        },
                    )
                except (HTTPError, URLError, TimeoutError) as exc:
                    status = getattr(exc, 'code', None)
                    write_json(
                        folder / f'network-{attempt}.json',
                        {
                            'status': status,
                            'error': type(exc).__name__,
                            'seconds': round(time.time() - started, 2),
                        },
                    )
                    if status == 429 and attempt < 4:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError(
                        f'{stage}: HTTP 状态 {status}，已保存请求回执'
                    ) from exc
                for choice in response.get('choices') or []:
                    choice.get('message', {}).pop('reasoning_content', None)
                write_json(
                    receipt,
                    {'response': response, 'seconds': round(time.time() - started, 2)},
                )
            response = read(receipt)['response']
            if not response.get('choices'):
                error = response.get('error') or {}
                write_json(
                    folder / f'error-{attempt}.json',
                    {
                        'code': error.get('code'),
                        'message': str(error.get('message', 'empty choices'))[:240],
                    },
                )
                code = str(error.get('code', ''))
                if attempt == 4 or code in {'400', '401', '403', '404'}:
                    raise RuntimeError(
                        f'{stage}: provider returned no choices ({code})'
                    )
                time.sleep(2**attempt)
                continue
            answer = response['choices'][0]['message'].get('content') or ''
            truncated = response['choices'][0].get('finish_reason') == 'length'
            if truncated:
                budget = min(16000, budget * 2)
            try:
                parsed = parse_model_json(answer)
                result = validate(parsed)
            except (TypeError, ValueError, KeyError, IndexError) as exc:
                write_json(
                    folder / f'repair-{attempt}.json', {'error': str(exc)[:1200]}
                )
                messages.extend(
                    [
                        {'role': 'assistant', 'content': answer},
                        {
                            'role': 'user',
                            'content': '校正后重新给完整 JSON。' + str(exc)[:1200],
                        },
                    ]
                )
                continue
            write_json(accepted, parsed)
            print('accepted', stage, flush=True)
            return result
        raise ValueError(f'{stage} model did not produce a valid decision')


def checked_ids(values, allowed, minimum, maximum):
    if (
        not isinstance(values, list)
        or not minimum <= len(values) <= maximum
        or any(not isinstance(v, str) or v not in allowed for v in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f'请选择 {minimum} 至 {maximum} 个不同的真实编号')
    return values


def rank(model, footage, context):
    rows = []
    for sid, scene in sorted(footage.scenes.items(), key=lambda kv: digest(kv[0])):
        place, sep, action = scene['record'].partition('|内容：')
        rows.append(
            [
                sid,
                place.split('|地点：')[-1][:80],
                (action if sep else scene['record'])[:150],
            ]
        )
    if not rows:
        raise ValueError('素材库为空')
    picked = []
    for start in range(0, len(rows), 100):
        page = rows[start : start + 100]

        def validate(data, page=page):
            ids = [row['id'] for row in data['choices']]
            checked_ids(ids, {r[0] for r in page}, 1, min(3, len(page)))
            return data['choices']

        picked.extend(
            model.ask(
                f'catalog-{start // 100 + 1}',
                '你是创作短片的选材剪辑师。从这一页独立比较能表现场景功能、角色空间关系和可剪表演的候选。'
                '保住参考的主要交流或行动，允许更换货物、原话、情绪、具体道具。场所证据和同一组演员的互动比偶然撞上一件道具重要。'
                '挑最多三个最值得实看的；只交 {"choices":[{"id":"编号","why":"可见的依据"}]}。',
                {'brief': context, 'catalog': page},
                validate,
            )
        )
    return picked


def plan_recorded_lines(model, clock, binding, shots, labels, context):
    from .redub import fit_to_recording, resolve_timeline

    roles = list(binding['cast'])
    focus = {
        str(i): name
        for i, name in enumerate(roles + ['@action', '@ensemble', '@setting'], 1)
    }
    result = {}
    for index in range(0, len(clock), 6):
        pending = clock[index : index + 6]
        errors = {}
        for attempt in range(4):

            def validate(value):
                if not isinstance(value.get('picks'), dict):
                    raise TypeError('picks 必须是键为句号的对象')
                return value['picks']

            answers = model.ask(
                f'line-block-{index + 1}-pass-{attempt + 1}',
                '为已固定的声音和演员自主剪辑。只提交 slots 中的句号，并为每句挑1至3刀。'
                '画面主体用 subjects 表中的整数；这个数字表示在画面上看谁，可选听者或物件。'
                '同一演员的说话近景可复用。给动作台词挑能从头看到变化发生的证据 e 编号，平稳的姿态则用0至100的整数指定段内位置。'
                '所选镜头总可用帧数必须够该句（30fps）。地点变化需有依据。'
                '返回 {"picks":{"句号":[["场:镜",主体整数,"e编号"],["场:镜",主体整数,50]]}}。每项只填三个值，勿在值里写说明。'
                '完整台词表用于理解前后文，但只回 slots 所列的句号。上次已验收的句号无需重报。',
                {
                    **context,
                    'cast': binding,
                    'subjects': focus,
                    'previous': list(result.items())[-2:],
                    'slots': [
                        [v['line'], v['role'], v.get('text', ''), v['frames']]
                        for v in pending
                    ],
                    'corrections': errors,
                },
                validate,
                budget=4200,
            )
            errors = {}
            for slot in pending:
                key = str(slot['line'])
                try:
                    selected = answers[key]
                    if not isinstance(selected, list) or not 1 <= len(selected) <= 3:
                        raise ValueError('每句应有1至3刀')
                    row = []
                    for shot, subject, where in selected:
                        if str(subject) not in focus:
                            raise ValueError(f'主体须填 {list(focus)} 中的整数')
                        cut = {'shot': shot, 'focus': focus[str(subject)]}
                        if isinstance(where, str) and where in labels:
                            cut['anchor'] = labels[where]
                        elif type(where) in (int, float):
                            cut['position'] = where
                        else:
                            raise ValueError('请给已看到的 e 编号或 0 至 100 的数字')
                        row.append(cut)
                    fitted = fit_to_recording([row], [slot], shots)
                    resolve_timeline(
                        {'cast': binding['cast'], 'lines': fitted},
                        [slot],
                        shots,
                        all_roles=roles,
                    )
                    result[key] = row
                except (KeyError, TypeError, ValueError) as exc:
                    errors[key] = {'why': str(exc)[:250], 'submitted': answers.get(key)}
            pending = [v for v in pending if str(v['line']) in errors]
            if not pending:
                break
        if pending:
            raise ValueError('仍有录音槽无法落在真实源区间：' + encode(errors))
    return [result[str(v['line'])] for v in clock]


def finish_edit(session, tools, model, context, nominees, clock):
    root = session.root
    if session.get('final'):
        return tools.call('finish', {'reason': '读取已交付版本'})
    seeds = [n['id'] for n in nominees]
    catalog = {}
    near = {}

    def expand(sid):
        if sid not in near:
            near[sid] = tools.call('neighbors', {'scene_id': sid})
        return near[sid]

    def summary(sid):
        item = tools.footage.scenes[sid]
        return {
            'record': item['record'][:650],
            'actors': {
                key: tools.footage.people.get(key, {}).get('appearance', '')
                for key in item['characters']
            },
        }

    for sid in seeds:
        catalog[sid] = summary(sid)
        for neighbor in expand(sid):
            key = neighbor['scene']
            catalog.setdefault(key, summary(key))

    def choose(data):
        checked_ids(data['places'], catalog, 1, min(3, len(catalog)))
        if not isinstance(data.get('why'), str):
            raise TypeError('说明为什么选择这些地方')
        return data

    sites = model.ask(
        'shortlist',
        '按场所、角色关系、能否剪出连续表演综合比较。相邻场有机会接上同一组演员，'
        '也可能已换角色或走到别处。挑最适合的1至3个主场候选，按优先级。看画面里谁在经营/主持或发起互动，谁走近/接受，'
        '以实际的空间和行为辨认角色。返回 {"places":["场编号"],"why":"比较依据"}。',
        {
            'brief': context,
            'nominations': nominees,
            'places': catalog,
            'neighbors': {k: [v['scene'] for v in vs] for k, vs in near.items()},
        },
        choose,
    )
    scope = dict.fromkeys(sites['places'])
    for sid in sites['places']:
        scope.update(dict.fromkeys(x['scene'] for x in expand(sid)))
    shots = {}
    inventory = {}
    for sid in scope:
        page = tools.call('scene', {'scene_id': sid, 'page': 1})
        rows = list(page['shots'])
        for i in range(2, math.ceil(page['count'] / 12) + 1):
            rows.extend(tools.call('scene', {'scene_id': sid, 'page': i})['shots'])
        shots.update({r['shot']: r for r in rows})
        inventory[sid] = {
            'people': page['people'],
            'shots': [
                [r['shot'], r['seconds'], r['people'], r['action'], r['speech']]
                for r in rows
            ],
        }
    if not shots:
        raise ValueError('候选场中没有可用片段')
    slot_rows = [
        [c['line'], c['role'], c.get('text', ''), c['frames']] for c in clock['lines']
    ]
    roles = list(dict.fromkeys(c['role'] for c in clock['lines']))

    def coverage(data):
        checked_ids(data['inspect'], shots, 1, min(7, len(shots)))
        if (
            not isinstance(data['neighbor_assessment'], str)
            or not data['neighbor_assessment'].strip()
        ):
            raise ValueError('说明相邻素材是否能接')
        return data

    coverage_plan = model.ask(
        'coverage',
        '结合配音所需的互动，决定哪1至7个镜头值得从头看到尾。优先核实能体现人物身份、'
        '一方主动示意或交付、另一方回应、动作由未发生到发生的镜头，也核实能反复用于不同台词的稳定姿态。'
        '考虑近邻里角色与来物能否连续、背景会不会跳；有用的近邻列一镜实看。'
        '覆盖最有希望的演员方案和关键动作。若出现第三个人，用位置和动作分辨谁实际在互动。'
        '返回 {"inspect":["场:镜"],"neighbor_assessment":"具体候选与空间/身份取舍"}。',
        {
            'brief': context,
            'shortlist': sites,
            'lines': slot_rows,
            'neighbors': near,
            'available': inventory,
        },
        coverage,
    )
    # A promising neighbor can be mentioned in prose after the primary inspection budget
    # is full. Give the actual tool request its own slot and validate its source.
    primary = coverage_plan['inspect'][0].split(':', 1)[0]
    neighbor_ids = {n['scene'] for n in expand(primary)}
    neighbor_shots = {k for k in shots if k.split(':', 1)[0] in neighbor_ids}
    seen_sites = {k.split(':', 1)[0] for k in coverage_plan['inspect']}
    missing = [
        sid
        for sid in sites['places']
        if sid not in seen_sites and inventory[sid]['shots']
    ]

    def extra_checks(data):
        if set(data['compare']) != set(missing):
            raise ValueError('为每处尚未实看的主场各选一镜')
        for sid, key in data['compare'].items():
            if key not in shots or key.split(':', 1)[0] != sid:
                raise ValueError('对照镜须来自对应主场')
        key = data.get('neighbor_shot')
        if key is not None and key not in neighbor_shots:
            raise ValueError('相邻复查须来自前后场')
        if not isinstance(data.get('reason'), str) or not data['reason'].strip():
            raise ValueError('请说明跨场取舍')
        return data

    extra = model.ask(
        'compare-places',
        '主场动作实看片单已经确定。现在另有独立预算，为列出的每个未看的主场各挑一镜，'
        '确认身份关系；再从当前优先主场的同源前后场选一镜，优先核实相同演员在另一角度的持续性，'
        '即使背景变化也可以先看再决定能否使用。只有确实没有可核对的相邻镜才填null。'
        '返回 {"compare":{"待核实场编号":"该场镜号"},"neighbor_shot":"相邻镜号或null","reason":"依据"}。',
        {
            'priority': primary,
            'coverage': coverage_plan,
            'unseen': missing,
            'neighbors': expand(primary),
            'available': {
                k: v for k, v in inventory.items() if k in set(missing) | neighbor_ids
            },
        },
        extra_checks,
    )
    inspect = list(
        dict.fromkeys(
            coverage_plan['inspect']
            + list(extra['compare'].values())
            + ([extra['neighbor_shot']] if extra['neighbor_shot'] else [])
        )
    )
    observed = tools.call('inspect_motion', {'shots': inspect})
    for shot, item in observed.items():
        shots[shot]['marks'] = item['marks']
    # Short labels keep long observation hashes out of the model's edit table.
    labels = {}
    evidence = {}
    for shot, item in observed.items():
        marks = []
        for m in item['marks']:
            label = f'e{len(labels) + 1}'
            labels[label] = m['id']
            marks.append([label, m['what'], m['first'], m['last']])
        evidence[shot] = {'pose': item['pose'], 'marks': marks}

    def casting(data):
        cast = data.get('cast')
        if (
            not isinstance(cast, dict)
            or set(cast) != set(roles)
            or any(not isinstance(v, str) or not v.strip() for v in cast.values())
            or len(set(cast.values())) != len(roles)
        ):
            raise ValueError('每个声音角色必须绑定到一个可区分的演员外观')
        if not isinstance(data.get('reason'), str) or not isinstance(
            data.get('gap'), str
        ):
            raise TypeError('缺少取舍与不确定点')
        return data

    binding = model.ask(
        'cast',
        '你已实看素材。按真实空间、主动行为、服饰外观绑定录音中每个角色。若外观相同，用可见差异区分。'
        '多人同框时仔细区别陪同者与实际对话对象。决定时间线上哪些可用、哪些会跳。返回 {"cast":{"角色":"已查证的演员外观"},'
        '"reason":"主场、人物及近邻的取舍","gap":"未证实的地方"}。',
        {
            'roles': roles,
            'brief': context,
            'shortlist': sites,
            'coverage': coverage_plan,
            'inventory': inventory,
            'observed': evidence,
        },
        casting,
    )
    raw_lines = plan_recorded_lines(
        model,
        clock['lines'],
        binding,
        shots,
        labels,
        {
            'brief': context,
            'all_lines': slot_rows,
            'inventory': inventory,
            'evidence': evidence,
        },
    )
    lock = dict(
        **binding,
        lines=raw_lines,
        evidence=[v['observation_id'] for v in observed.values()],
    )
    # A new multi-voice edit enters the same picture review as a reopened cut.
    # A session already locked by an earlier version can finish its original edit.
    if len(roles) > 1 and (
        not session.get('redub_timeline') or session.get('recut_source')
    ):
        from .dialogue_edit import finish_recut, prepare_coverage
        from .redub import fit_to_recording, resolve_timeline

        rough = resolve_timeline(
            {
                'cast': binding['cast'],
                'lines': fit_to_recording(raw_lines, clock['lines'], shots),
            },
            clock['lines'],
            shots,
        )
        prepared = prepare_coverage(
            session,
            tools,
            model,
            clock,
            binding['cast'],
            {'cuts': rough, 'sha256': digest([binding['cast'], clock, rough])},
        )
        winner = finish_recut(session, tools, model, clock, *prepared)
        lock['lines'] = winner['lines']
        preview = winner['preview']
        reviews = winner['review']['observations']
    else:
        tools.call('lock_redub', lock)
        preview = tools.call('preview', {})
        reviews = []
        for i in range(math.ceil(preview['seconds'] / 50)):
            reviews.append(
                tools.call(
                    'look',
                    {
                        'target': 'preview',
                        'silent': True,
                        'start': 50 * i,
                        'end': min(50 * (i + 1), preview['seconds']),
                        'question': '静音看实际剪好的画面，先描述地点和持续出现的人。谁主动做了什么、谁在回应？写出发生在画面里的可见动作与大致秒数，哪些段落认不出谁在说，哪些要靠声音才能懂。不要补写剧情。',
                    },
                )
            )
    write_json(
        root / 'selection.json',
        {
            'catalog_size': len(tools.footage.scenes),
            'nominees': nominees,
            'neighbors': near,
            'shortlist': sites,
            'coverage': coverage_plan,
            'additional_inspections': extra,
            'binding': binding,
            'observed': observed,
            'lock': lock,
            'preview': preview,
            'reviews': reviews,
        },
    )
    return tools.call('finish', {'status':'silent_reviewed','reason':'已逐段静音复看当前固定配音导出。'})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('run', 'reference', 'library', 'server', 'audio', 'clock', 'brief'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--memory-store', type=Path)
    parser.add_argument('--skill-track', default='stable')
    parser.add_argument('--rank-only', action='store_true')
    parser.add_argument(
        '--recut-from',
        type=Path,
        help='重剪已完成的固定配音会话，沿用其角色、素材场景和逐句录音。',
    )
    args = parser.parse_args()
    with Session(args.run) as session, session.lock('recorded-edit'):
        manifest = bind(
            session,
            args.reference,
            args.library,
            args.server,
            store=args.memory_store,
            memory=bool(args.memory_store),
            skill_track=args.skill_track,
        )
        clock = read(args.clock)
        if (
            clock.get('reference_sha')
            and clock['reference_sha'] != manifest['reference_sha256']
        ):
            raise ValueError('参考片与录音时钟的来源不一致')
        bind_recording(session, clock, args.audio)
        brief = read(args.brief)
        if not isinstance(brief, dict) or any(
            not isinstance(brief.get(k), str) or not brief[k].strip()
            for k in ('place', 'performers', 'interaction')
        ):
            raise ValueError('选材需求须提供 place、performers、interaction')
        if session.get('recorded_brief') not in (None, brief):
            raise ValueError('续跑的选材需求已改变')
        with session.db:
            session.put('recorded_brief', brief)
            session.put('selection_brief', brief)
        tools = Tools(session)
        context = {
            'reference_brief': brief,
            'experience': tools.call('state', {})['decision_context'],
        }
        model = Decisions(session.root, args.server)
        os.environ['Z_AI_API_KEY'] = model.key
        if args.recut_from:
            from .dialogue_edit import recut

            return recut(session, tools, model, clock, args.recut_from)
        nominees = rank(model, tools.footage, context)
        if not args.rank_only:
            finish_edit(session, tools, model, context, nominees, clock)


if __name__ == '__main__':
    main()
