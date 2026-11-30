"""Cut a fixed cast and recording around readable changes of speaker."""

import itertools
import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from omni_story.library.state import write_json

from . import media
from .session import digest, encode


def read_previous(session, tools, clock, previous):
    previous = Path(previous).resolve()
    if previous == session.root:
        raise ValueError('请在新的运行目录重剪')
    with closing(
        sqlite3.connect((previous / 'session.sqlite').as_uri() + '?mode=ro', uri=True)
    ) as db:

        def state(name):
            row = db.execute('select value from state where name=?', (name,)).fetchone()
            if not row:
                raise ValueError(f'原会话缺少 {name}')
            return json.loads(row[0])

        if state('redub_clock') != clock or any(
            state('manifest')[k] != tools.manifest[k]
            for k in ('reference_sha256', 'library_index_sha256')
        ):
            raise ValueError('重剪须沿用同一参考、同一素材库和录音')
        old = state('preview')
        cast = state('redub_cast')
    return cast, old


def prepare_coverage(session, tools, model, clock, cast, old):
    if session.get('recut_source') not in (None, old['sha256']):
        raise ValueError('续跑的粗剪已改变')
    with session.db:
        session.put('recut_source', old['sha256'])
    inventory = {}
    sources = {}
    for sid in dict.fromkeys(c['shot'].split(':')[0] for c in old['cuts']):
        first = tools.call('scene', {'scene_id': sid, 'page': 1})
        rows = list(first['shots'])
        for page in range(2, math.ceil(first['count'] / 12) + 1):
            rows += tools.call('scene', {'scene_id': sid, 'page': page})['shots']
        for v in rows:
            key = v['shot']
            raw = tools.footage.shot(key)
            sources[key] = raw
            inventory[key] = [v['seconds'], v['people'], v['action'], v['speech']]

    def verify(d):
        if set(d['portraits']) != set(cast):
            raise ValueError('请逐角色选近景')
        for choices in d['portraits'].values():
            if not isinstance(choices, list) or not 1 <= len(choices) <= 4:
                raise ValueError('各角色选1至4个待核对的近景')
        if not isinstance(d['events'], list) or not isinstance(d['establish'], list):
            raise TypeError('补全 events、establish')
        for ev in d['events']:
            if ev['line'] not in [r['line'] for r in clock['lines']] or not ev['what']:
                raise ValueError('动作需要保留的句号和描述')
            if ev['shot'] not in inventory or not isinstance(ev['aliases'], list):
                raise ValueError('动作镜头无效')
        keys = (
            [k for ids in d['portraits'].values() for k in ids]
            + d['establish']
            + [k for ev in d['events'] for k in [ev['shot'], *ev['aliases']]]
        )
        if any(k not in inventory for k in keys):
            raise ValueError('使用真实场:镜编号')
        return d

    rows = [[r['line'], r['role'], r['text'], r['frames']] for r in clock['lines']]
    brief = model.ask(
        'turn-coverage',
        '你要重新剪已有对白片。为每个声音角色找最清楚、可反复切回的单人正面或过肩近景。面罩遮嘴时用脸朝向与构图。'
        '仔细翻本场剩余镜头，优先同一地点。陪同者不是对白角色。挑少量交代双方站位的全景。'
        '再检查上版频繁使用的源镜头：把发生一次就改变状态的具体叙事动作绑定到最合适的一句，其他问答只用稳定姿态。'
        '同次动作的重叠镜号/延续机位填 aliases，勿把同演员的不同稳定特写归到同一动作。'
        '返回 {"portraits":{"角色":["镜号"]},"establish":["镜号"],"events":[{"what":"具体动作","line":句号,"shot":"能演完整的一镜","aliases":["同一动作其他镜号"]}]}。没有一次性动作可空。',
        {
            'cast': cast,
            'audio': rows,
            'previous': [[c['line'], c['shot']] for c in old['cuts']],
            'inventory': inventory,
        },
        verify,
    )
    keys = list(
        dict.fromkeys(
            [k for ids in brief['portraits'].values() for k in ids]
            + brief['establish']
            + [e['shot'] for e in brief['events']]
        )
    )
    config = tools.config

    def observe(key):
        src = sources[key]
        length = min(60, src['seconds'])
        question = (
            '只描述实际可见的画面，识别主体服饰与朝向，是否从开头到结尾一直看得清同一个人的脸，旁边是否有更抢眼的陪同者。'
            '若作为某人的说话近景，给出可用段内秒数、适合取景的主体位置（左、中、右，上下位置）。'
            '如果只有手部物品或两人同框而无明确主体请说清。一次性的动作指出发动与完成。'
            '简短描述，不要猜台词。'
        )
        return media.view(
            session.root,
            config,
            Path(src['source']),
            src['start'],
            src['start'] + length,
            question,
            silent=True,
        )

    unique = {}
    for k in keys:
        src = sources[k]
        unique.setdefault((src['source_sha'], src['start'], src['seconds']), []).append(
            k
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        groups = list(unique.values())
        observations = {
            k: result
            for group, result in zip(groups, pool.map(observe, [g[0] for g in groups]))
            for k in group
        }
    data = {
        'cast': cast,
        'coverage': brief,
        'observations': observations,
        'recording': rows,
        'previous_sha': old['sha256'],
        'old_cuts': old['cuts'],
    }
    write_json(session.root / 'turn-coverage.json', data)
    return data, sources


def recut(session, tools, model, clock, previous):
    cast, old = read_previous(session, tools, clock, previous)
    if session.get('recut_source') not in (None, old['sha256']):
        raise ValueError('续跑的粗剪已改变')
    if not session.get('final'):
        prepared = prepare_coverage(session, tools, model, clock, cast, old)
        finish_recut(session, tools, model, clock, *prepared)
    return tools.call('finish', {'status':'silent_reviewed','reason': '已对固定录音成片逐段静音复看。'})


def free_windows(start, end, busy):
    """Return the portions of a source-frame interval outside protected actions."""
    windows = [(start, end)]
    for lo, hi in sorted(busy):
        windows = [
            piece
            for a, b in windows
            for piece in ((a, min(b, lo)), (max(a, hi), b))
            if piece[0] < piece[1]
        ]
    return windows


def picture_options(model, data, sources):
    from .redub import checked_framing

    clock = {row[0]: row for row in data['recording']}
    old = data['old_cuts']
    events = []
    reserved = {}
    # Preserve the occurrence already used at the chosen semantic beat. The
    # old cut supplies the actual source in/out, even for overlapping shot IDs.
    for item in data['coverage']['events']:
        key = item['shot']
        candidates = {key, *item['aliases']}
        occurrences = [c for c in old if c['shot'] in candidates]
        if len({c['line'] for c in occurrences}) < 2:
            continue
        line = item['line']
        chosen = next((c for c in occurrences if c['line'] == line), None)
        src = sources[key if not chosen else chosen['shot']]
        key = key if not chosen else chosen['shot']
        start = round(chosen['offset'] * 30) if chosen else 0
        length = min(
            math.floor(src['seconds'] * 30 + 1e-6) - start,
            clock[line][3],
            chosen['frames'] if chosen else clock[line][3],
        )
        if length <= 0:
            raise ValueError('受保护动作没有可用帧')
        events.append(
            {
                'kind': 'event',
                'role': clock[line][1],
                'line': line,
                'shot': key,
                'start': start,
                'end': start + length,
                'framing': [0, 0, 100],
                'note': item['what'],
            }
        )
        for alias in candidates:
            ar = sources[alias]
            base = round(ar['start'] * 30)
            reserved.setdefault(ar['source_sha'], []).append(
                (base, base + math.floor(ar['seconds'] * 30 + 1e-6))
            )
    obs = {k: i['observation'] for k, i in data['observations'].items()}
    meta = {
        k: [math.floor(sources[k]['seconds'] * 30 + 1e-6), sources[k]['action'], obs[k]]
        for k in obs
    }

    def parse(value):
        cards = []
        for row in value['cards']:
            shot, role, lo, hi, box = row
            if shot not in meta or role not in set(data['cast']) | {'@ensemble'}:
                raise ValueError('镜号或角色不在输入清单')
            if (
                type(lo) is not int
                or type(hi) is not int
                or not 0 <= lo < hi <= meta[shot][0]
            ):
                raise ValueError(f'{shot} 帧范围须在0到{meta[shot][0]}内')
            checked_framing(box)
            src = sources[shot]
            base = round(src['start'] * 30)
            for a, b in free_windows(
                base + lo, base + hi, reserved.get(src['source_sha'], [])
            ):
                if b - a >= 6:
                    cards.append(
                        {
                            'shot': shot,
                            'role': role,
                            'start': a - base,
                            'end': b - base,
                            'framing': box,
                            'kind': 'shared' if role == '@ensemble' else 'portrait',
                        }
                    )
        for role in data['cast']:
            if not any(c['role'] == role and c['kind'] == 'portrait' for c in cards):
                raise ValueError(
                    f'{role} 没有避开一次性动作的可用近景，请从其他已看的镜头选择可单独看到它的一段'
                )
        return cards

    portraits = model.ask(
        'usable-portraits',
        '根据实际观看，制作可反复切回的说者正反打素材表。每个角色给2至4种可辨脸的选择，至少一项尽可能长。'
        '优先主场、真正单人近景；多人同框时从原画裁出一个主体，避免陪同者的嘴更抢眼。'
        '若在转身或拿出物品后才有稳定面部，只用该动作完成后的时段。可选少量能交代双方站位的全景，角色填 @ensemble。'
        '禁止把仅是货品、对手或一只手的镜头充当该角色的近景。受保护动作留给专门的句子。'
        '返回 {"cards":[["镜号","准确角色名",段内起帧,段内出帧,[取景左%,取景上%,取景尺寸%]],...]}。帧率30，出帧不含。'
        '取景为整数，尺寸40至100；横纵都保留同样比例，[0,0,100]为全画幅。确保眼睛、头部及朝向清楚。',
        {'cast': data['cast'], 'sources': meta, 'already_reserved': events},
        parse,
    )
    return {f'v{i}': card for i, card in enumerate(events + portraits, 1)}


def check_portrait_framing(session, tools, model, data, cards, sources):
    """Watch proposed crops next to the original before allowing them into dialogue."""
    cast = data['cast']
    portraits = {key: c for key, c in cards.items() if c['kind'] == 'portrait'}
    candidates = {}
    for key, card in portraits.items():
        x, y, size = card['framing']
        candidates[key] = [
            [0, 0, 100],
            [x, y, size],
            [x // 2, y // 2, (100 + size) // 2],
        ]

    def inspect(key, alternate_boxes=None):
        c = portraits[key]
        src = sources[c['shot']]
        lo = src['start'] + c['start'] / 30
        span = (c['end'] - c['start']) / 30
        boxes = alternate_boxes or candidates[key]
        folder = session.root / 'framing' / digest([src['source_sha'], lo, span, boxes])
        folder.mkdir(parents=True, exist_ok=True)
        strip = folder / 'compare.mp4'
        with session.lock('framing-' + folder.name):
            if not strip.is_file():
                branches = ''.join(f'[v{i}]' for i in range(3))
                graphs = [f'[0:v]split=3{branches}']
                for i, (x, y, size) in enumerate(boxes):
                    graphs.append(
                        f'[v{i}]crop=iw*{size}/100:ih*{size}/100:iw*{x}/100:ih*{y}/100,scale=320:180,setsar=1[f{i}]'
                    )
                graphs.append('[f0][f1][f2]hstack=3,pad=960:540:0:180[v]')
                tmp = folder / 'compare.part.mp4'
                media.ff(
                    '-ss',
                    lo,
                    '-t',
                    span,
                    '-i',
                    src['source'],
                    '-filter_complex',
                    ';'.join(graphs),
                    '-map',
                    '[v]',
                    '-an',
                    '-r',
                    8,
                    '-c:v',
                    'libx264',
                    '-threads',
                    2,
                    tmp,
                )
                tmp.replace(strip)
        return media.view(
            session.root,
            tools.config,
            strip.resolve(),
            0,
            media.duration(strip),
            (
                '画面中央横排三个同步版本，左A原幅、中B裁切、右C较松。要找的主体外观：'
                if alternate_boxes is None
                else '画面横排同步三格，左A原方案，中B和右C是竖向位置调整后的镜头。请辨认真正的发言主体，从中段到末尾哪一格持续框住该角色双眼和嘴，同时去掉那位抢眼的陪同者？尤其不要把邻近角色当作主角。主体外观：'
            )
            + cast[c['role']]
            + '。逐格看三种取景，分别说明主体是否持续占主位、眼部和嘴部是否同时在框内、脸是否有实际说话动作、有无陪同者抢走主位。'
            '只有额头或眼睛、主要露后脑、只展示物品都不能当讲话近景。最后指出最清楚的一格或都不适用。不要复述镜号。',
            silent=True,
        )

    groups = {}
    for k, c in portraits.items():
        src = sources[c['shot']]
        token = (
            src['source_sha'],
            src['start'] + c['start'] / 30,
            c['end'] - c['start'],
            c['role'],
            tuple(c['framing']),
        )
        groups.setdefault(token, []).append(k)
    with ThreadPoolExecutor(max_workers=2) as pool:
        grouped = list(groups.values())
        observations = {
            k: ob
            for ks, ob in zip(grouped, pool.map(inspect, [ks[0] for ks in grouped]))
            for k in ks
        }

    def verify(reply):
        result = reply['choices']
        if set(result) != set(portraits) or any(
            v not in {'A', 'B', 'C', 'X'} for v in result.values()
        ):
            raise ValueError(
                f'choices 的键必须恰好是 {list(portraits)}；每个值为一个字母 A、B、C 或 X'
            )
        for role in cast:
            if not any(
                portraits[k]['role'] == role and v != 'X' for k, v in result.items()
            ):
                raise ValueError(
                    f'{role} 没有经检查可辨的说者；可采用画面确实看得清演员的原幅'
                )
        return result

    decided = model.ask(
        'resolve-framing',
        '仅根据三联画实看片记录，给每卡选眼睛和嘴均在框内、最能认出该角色在讲话的一格。'
        '并排几个人争主体、只有后脑或任何版本都看不见嘴和眼的反应镜选X，不充当说者近景。'
        '同样可辨时宁取原画，不必放大。输出结构由 output_template 给定，保留其中所有键名，将 null 填为单个字母。',
        {
            'output_template': {'choices': dict.fromkeys(portraits)},
            'candidate_reviews': [
                [k, portraits[k]['role'], v['observation']]
                for k, v in observations.items()
            ],
        },
        verify,
    )
    result = {}
    for k, c in cards.items():
        if k not in portraits:
            result[k] = c
        elif decided[k] != 'X':
            result[k] = {**c, 'framing': candidates[k]['ABC'.index(decided[k])]}
        else:
            result[k] = {
                **c,
                'role': '@ensemble',
                'kind': 'shared',
                'framing': [0, 0, 100],
            }
    # If only a wide view survived for a role, try moving the close-up vertically.
    # A face near the bottom may have been cut at the mouth by the first crop.
    recovered = {}
    for role in cast:
        retained = [
            k
            for k, c in result.items()
            if c['kind'] == 'portrait' and c['role'] == role
        ]
        if len(retained) != 1:
            continue
        key = retained[0]
        x, _, size = portraits[key]['framing']
        if size >= 85 or result[key]['framing'][2] != 100:
            continue
        boxes = [
            result[key]['framing'],
            [x, (100 - size) // 2, size],
            [x, 100 - size, size],
        ]
        observation = inspect(key, boxes)

        def choice(reply):
            letter = reply.get('choice')
            if letter not in ('A', 'B', 'C'):
                raise ValueError('只填一个字母 A B 或 C')
            return letter

        letter = model.ask(
            'repair-face-position',
            '依据这段三联画观察，选择在交谈过程中最多时间能将目标的眼睛和嘴同时留在画面、又能排除陪同者的一个版本。'
            '优先清楚且只有目标的脸。忽略看不清的耳朵边缘。如果两个新框都裁坏了目标的脸则保留A。返回 {"choice":"单个字母"}。',
            {'target': cast[role], 'observation': observation['observation']},
            choice,
        )
        result[key] = {**result[key], 'framing': boxes['ABC'.index(letter)]}
        recovered[key] = {
            'boxes': boxes,
            'observation': observation,
            'selected': letter,
        }
    write_json(
        session.root / 'framing-review.json',
        {
            'selected': decided,
            'observations': observations,
            'candidates': candidates,
            'recovered': recovered,
        },
    )
    return result


def assemble(slot, picks, cards, *, changes_speaker=False, hold_speaker=False):
    """Allocate real source frames. Event intervals cannot migrate to another line."""
    line, role, _, frames = slot
    if (
        not isinstance(picks, list)
        or not picks
        or len(picks) > 4
        or len(set(picks)) != len(picks)
        or any(k not in cards for k in picks)
    ):
        raise ValueError('请选择1至4个不同的可用镜头卡')
    chosen = [cards[k] for k in picks]
    required = {
        k for k, c in cards.items() if c.get('line') == line and c['kind'] == 'event'
    }
    if {k for k in picks if cards[k]['kind'] == 'event'} != required:
        raise ValueError(f'本句必须且只能包含动作卡 {sorted(required)}')
    if changes_speaker and chosen[0]['role'] != role:
        raise ValueError(f'声音换到 {role}，第一镜需先交代这位说者')
    if hold_speaker and not required:
        full = any(
            c['kind'] == 'portrait'
            and c['role'] == role
            and c['end'] - c['start'] >= frames
            for c in cards.values()
        )
        if (full and any(c['role'] != role for c in chosen)) or chosen[-1][
            'role'
        ] != role:
            raise ValueError(
                f'此句处于核心交锋，已有可用正反打时须让 {role} 接住整句，末镜也应能辨认说者'
            )
    capacities = [c['end'] - c['start'] for c in chosen]
    lengths = [cap if c['kind'] == 'event' else 1 for cap, c in zip(capacities, chosen)]
    if sum(capacities) < frames or sum(lengths) > frames:
        raise ValueError(
            f'需{frames}帧，当前容量{sum(capacities)}，固定动作及其他镜头至少需{sum(lengths)}帧'
        )
    speaker_frames = sum(n for n, c in zip(lengths, chosen) if c['role'] == role)
    for remaining in range(frames - sum(lengths), 0, -1):
        candidates = [j for j in range(len(chosen)) if lengths[j] < capacities[j]]
        if speaker_frames + remaining <= (frames + 1) // 2:
            candidates = [j for j in candidates if chosen[j]['role'] == role]
            if not candidates:
                raise ValueError(f'{role} 的可用近景不足半句')
        j = min(candidates, key=lengths.__getitem__)
        speaker_frames += chosen[j]['role'] == role
        lengths[j] += 1
    if sum(n for n, c in zip(lengths, chosen) if c['role'] == role) * 2 < frames:
        raise ValueError(f'说者 {role} 需要在至少一半的句长中成为可辨主体')
    cuts = []
    for c, n in zip(chosen, lengths):
        start = (
            c['start']
            if c['kind'] == 'event'
            else c['start'] + (c['end'] - c['start'] - n) // 2
        )
        cuts.append(
            {
                'shot': c['shot'],
                'focus': c['role'],
                'offset': start / 30,
                'frames': n,
                'framing': c['framing'],
            }
        )
    return cuts


def plan_turns(model, data, cards, prior=None, problems=None, *, exchange=()):
    slots = data['recording']
    choices = {} if prior is None else dict(prior)
    todo = [r for r in slots if prior is None or r[0] in problems]
    notes = {str(k): v for k, v in (problems or {}).items()}
    changes = {b[0] for a, b in itertools.pairwise(slots) if a[1] != b[1]}
    for i in range(0, len(todo), 6):
        pending = todo[i : i + 6]
        for attempt in range(4):
            if not pending:
                break

            def validate(reply):
                if not isinstance(reply.get('picks'), dict):
                    raise TypeError('需要句号->镜头卡列表')
                picks = {}
                for key, ids in reply['picks'].items():
                    if not isinstance(ids, list):
                        raise TypeError('每句的镜头选择应为列表')
                    # Some providers echo the numbered suffix of a card identifier.
                    picks[key] = [
                        f'v{i}' if str(i).isdecimal() and f'v{i}' in cards else i
                        for i in ids
                    ]
                return picks

            answers = model.ask(
                'turn-plan',
                '按给定卡片给每句安排画面，允许稳定的说话近景反复切回。'
                '角色换人立即让画面换到另一位的清楚近景。能用一个清楚近景接住整句就留给他。'
                '按台词本意在合适的地方交代双方方位。一次性动作只能按绑定句号完整出现一次。'
                '稀缺素材可在一句内切听者或交代方位，至少一半句长要读得出说话者。避免每句都换地点。'
                '若给出了匿名静音复看意见，换掉认错主体的构图，优先更清楚的单人脸。'
                '返回 {"picks":{"句号":["卡号"],...}}，只回复 pending 中的句号。每句1至4项，总容量须足够。',
                {
                    'cast': data['cast'],
                    'clock': slots,
                    'cards': cards,
                    'prior': choices,
                    '重点正反打（有够长的说者近景便整句留给说者，句末须看清该角色）': list(
                        exchange
                    ),
                    'pending': [r[0] for r in pending],
                    'feedback': notes,
                },
                validate,
            )
            retry = []
            for row in pending:
                key = str(row[0])
                try:
                    ids = answers[key]
                    assemble(
                        row,
                        ids,
                        cards,
                        changes_speaker=row[0] in changes,
                        hold_speaker=row[0] in exchange,
                    )
                    choices[key] = ids
                except (KeyError, TypeError, ValueError) as exc:
                    notes = {**notes, key: str(exc)}
                    retry.append(row)
            pending = retry
        if pending:
            raise ValueError(f'未完成的句号 {[r[0] for r in pending]}：{notes}')
    return choices


def select_exchange(model, rows):
    if len(rows) < 3:
        return [r[0] for r in rows]

    def check(v):
        ids = v['lines']
        if (
            isinstance(ids, list)
            and ids
            and all(isinstance(r, list) and r in rows for r in ids)
        ):
            ids = [r[0] for r in ids]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 6
            or any(type(n) is not int for n in ids)
            or ids != list(range(min(ids), max(ids) + 1))
            or not set(ids) <= {r[0] for r in rows}
        ):
            raise ValueError('需给出1至6个连续真实句号')
        return ids

    return model.ask(
        'key-exchange',
        '选声音记录中最值得单独静音检验的连续问、答、追问、再答。若非问答，选主旨最依赖听说关系的一小段。只返回 {"lines":[连续句号]}。',
        {'lines': rows},
        check,
    )


def silent_review(session, tools, model, preview, clock, cast, exchange):
    """Describe the actual silent cuts before mapping appearances to expected turns."""
    path = Path(preview['path'])
    groups = []
    group = []
    for slot in clock['lines']:
        if group and (
            (slot['line'] in exchange) != (group[-1]['line'] in exchange)
            or len(group) >= 6
            or slot['end_frame'] - group[0]['start_frame'] > 30 * 45
        ):
            groups.append(group)
            group = []
        group.append(slot)
    if group:
        groups.append(group)
    config = tools.config

    def watch(slots):
        first = slots[0]['start_frame']
        times = [
            [
                v['line'],
                round((v['start_frame'] - first) / 30, 2),
                round((v['end_frame'] - first) / 30, 2),
            ]
            for v in slots
        ]
        question = (
            '这是一部匿名的静音短片片段。不给角色表或台词。请逐时段报告实际画面中主位人物的颜色、面部、服饰和朝向，'
            '再独立判断从剪点和人物视线看，这一拍像是谁在向谁讲话。头盔等遮嘴时可根据正反打推断；'
            '仅能看见同框、认不出发言主体时说不明。不要凭轮流规律补答案。逐个列出以下编号和判断，并说明是否看到同一个一次性动作来回重播。'
            '时段（编号、局部起秒、出秒）' + encode(times)
        )
        return media.view(
            session.root,
            config,
            path,
            first / 30,
            slots[-1]['end_frame'] / 30,
            question,
            silent=True,
        )

    with ThreadPoolExecutor(max_workers=min(2, len(groups))) as pool:
        observations = list(pool.map(watch, groups))
    ids = [slot['line'] for slot in clock['lines']]

    def validate(reply):
        rows = reply['subjects']
        if (
            not isinstance(rows, dict)
            or set(rows) != {str(n) for n in ids}
            or any(r not in {*cast, '?'} for r in rows.values())
        ):
            raise ValueError('每个编号均需映射为角色名或 ?')
        return rows

    mapped = model.ask(
        'read-blind-observations',
        '下列记录是评审看静音画面所得。只按评审对每一拍的发言主体外观作映射。'
        '如果记录只有物件、众人同框或无法判断谁在回应，填 ?。不要根据句号、交替规律补全。只返回 {"subjects":{"编号":"角色名或?"}}。',
        {
            'appearance_key': cast,
            'ids': ids,
            'observations': [o['observation'] for o in observations],
        },
        validate,
    )
    hits = {v['line']: mapped[str(v['line'])] == v['role'] for v in clock['lines']}
    turns = [
        (a['line'], b['line'])
        for a, b in zip(clock['lines'], clock['lines'][1:])
        if a['role'] != b['role']
    ]
    return {
        'observations': observations,
        'subjects': mapped,
        'matches': sum(hits.values()),
        'core_matches': sum(hits[i] for i in exchange),
        'clear_switches': sum(hits[a] and hits[b] for a, b in turns),
        'switches': len(turns),
        'unclear': [i for i in ids if not hits[i]],
        'source_sha256': preview['sha256'],
        'silent': True,
    }


def finish_recut(session, tools, model, clock, data, sources):
    from omni_story.library.media import sha256_file

    from .redub import render_locked, resolve_timeline

    cards = picture_options(model, data, sources)
    cards = check_portrait_framing(session, tools, model, data, cards, sources)
    exchange = select_exchange(model, data['recording'])
    trials = []
    choices = None
    problems = None
    changes = {
        b[0] for a, b in zip(data['recording'], data['recording'][1:]) if a[1] != b[1]
    }
    for number in range(3):
        choices = plan_turns(model, data, cards, choices, problems, exchange=exchange)
        lines = [
            assemble(
                row,
                choices[str(row[0])],
                cards,
                changes_speaker=row[0] in changes,
                hold_speaker=row[0] in exchange,
            )
            for row in data['recording']
        ]
        table = resolve_timeline(
            {'cast': data['cast'], 'lines': lines}, clock['lines'], sources
        )
        if any(t['timeline'] == table for t in trials):
            break
        folder = session.root / f'turn-pass-{number + 1}.json'
        if (
            folder.exists()
            and (saved := json.loads(folder.read_text()))['timeline'] == table
            and Path(saved['preview']['path']).is_file()
            and sha256_file(Path(saved['preview']['path']))
            == saved['preview']['sha256']
        ):
            trial = saved
        else:
            preview = render_locked(session, tools.footage, timeline=table)
            review = silent_review(
                session, tools, model, preview, clock, data['cast'], exchange
            )
            trial = {
                'choices': choices,
                'lines': lines,
                'timeline': table,
                'preview': preview,
                'review': review,
            }
            write_json(folder, trial)
        trials.append(trial)
        review = trial['review']
        if not review['unclear']:
            break
        problems = {
            i: f"这一句的声音角色是 {clock['lines'][i - 1]['role']}，静音复看辨认为 {review['subjects'][str(i)]}。请另选更清楚的演员近景或先让主体出现。"
            for i in review['unclear']
        }
        if number < 2:
            print('silent picture repair', sorted(problems), flush=True)

    def grade(t):
        v = t['review']
        return v['core_matches'], v['clear_switches'], v['matches']

    chosen = max(trials, key=grade)
    tools.call(
        'lock_redub',
        {
            'cast': data['cast'],
            'lines': chosen['lines'],
            'reason': '按角色近景、单次叙事动作与实际静音复看锁片。',
            'gap': '静音评审未识别或认错的句号：' + str(chosen['review']['unclear']),
            'evidence': [
                o['observation_id'] for o in chosen['review']['observations'][:12]
            ],
        },
    )
    if session.get('redub_timeline') != chosen['timeline']:
        raise ValueError('实际锁片与复看的时间线不同')
    if (
        sha256_file(Path(chosen['preview']['path']))
        != chosen['review']['source_sha256']
    ):
        raise ValueError('复看片已变化')
    with session.db:
        session.put('preview', chosen['preview'])
        duration=sum(slot['frames'] for slot in clock['lines'])/30
        session.put('preview_review',{'version':chosen['review']['source_sha256'],
            'unreviewed_seconds':[[0,duration]],'unreviewed_silent_seconds':[],
            'silent_observations':chosen['review']['observations'],'unclear':chosen['review']['unclear']})
        session.put('viewed_preview_sha256', None)
    write_json(
        session.root / 'turn-result.json',
        {
            'cast': data['cast'],
            'source_cut': data['previous_sha'],
            'cards': cards,
            'exchange': exchange,
            'selected': trials.index(chosen) + 1,
            'trials': [
                {
                    'pass': i + 1,
                    'review': t['review'],
                    'film_sha': t['preview']['sha256'],
                }
                for i, t in enumerate(trials)
            ],
            'choices': chosen['choices'],
            'preview': chosen['preview'],
        },
    )
    return chosen
