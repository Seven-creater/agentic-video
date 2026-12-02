"""Resolve a visual edit against a fixed recording, in output frames at 30 fps."""

import math


def motion_marks(data, seconds, receipt):
    if not isinstance(data.get('pose'), str) or not isinstance(
        data.get('changes'), list
    ):
        raise TypeError('动作观察缺字段')
    capacity = math.floor(seconds * 30 + 1e-6)
    marks = []
    for change in data['changes'][:3]:
        if not isinstance(change, dict):
            continue
        start, end = change.get('before'), change.get('after')
        if (
            type(start) not in (float, int)
            or type(end) not in (float, int)
            or not 0 <= start < end <= seconds + 0.05
            or not isinstance(change.get('what'), str)
        ):
            continue
        first = max(0, math.floor(start * 30) - 3)
        last = min(capacity, math.ceil(end * 30) + 3)
        if first < last:
            marks.append(
                {
                    'id': f'{receipt}:{len(marks) + 1}',
                    'first': first,
                    'last': last,
                    'what': change['what'],
                }
            )
    return marks


def fit_to_recording(lines, clock, shots):
    """Place the editor's selected pictures inside each recorded line."""
    if not isinstance(lines, list) or len(lines) != len(clock):
        raise ValueError(f'共 {len(clock)} 句，请逐句排画')
    errors = []
    output = []
    for slot, cuts in zip(clock, lines):
        try:
            if not isinstance(cuts, list) or not cuts:
                raise ValueError('缺少画面')
            if not any('position' in item or 'anchor' in item for item in cuts):
                output.append(cuts)
                continue
            sizes = []
            anchors = []
            for item in cuts:
                if (
                    set(item)
                    not in ({'shot', 'focus', 'position'}, {'shot', 'focus', 'anchor'})
                    or item['shot'] not in shots
                ):
                    raise ValueError('请填已查过的 shot、focus 和 position 或 anchor')
                pos = item.get('position', 0)
                if type(pos) not in (int, float) or not 0 <= pos <= 100:
                    raise ValueError('position 范围为 0 至 100')
                mark = None
                if 'anchor' in item:
                    mark = next(
                        (
                            m
                            for m in shots[item['shot']].get('marks', [])
                            if m['id'] == item['anchor']
                        ),
                        None,
                    )
                    if mark is None:
                        raise ValueError('动作证据不属于所选镜头')
                anchors.append(mark)
                sizes.append(math.floor(shots[item['shot']]['seconds'] * 30 + 1e-6))
            if (
                sum(sizes) < slot['frames']
                or len(sizes) > slot['frames']
                or min(sizes) < 1
            ):
                raise ValueError(
                    f'这句要 {slot["frames"]} 帧，所选 {len(sizes)} 镜共 {sum(sizes)} 帧'
                )
            spans = [m['last'] - m['first'] if m else 1 for m in anchors]
            if sum(spans) > slot['frames']:
                raise ValueError(
                    f'完整动作及其余分镜至少要 {sum(spans)} 帧，本句仅有 {slot["frames"]} 帧，容不下完整动作'
                )
            for _ in range(slot['frames'] - sum(spans)):
                available = (i for i, n in enumerate(spans) if n < sizes[i])
                spans[min(available, key=spans.__getitem__)] += 1
            output.append(
                [
                    {
                        'shot': item['shot'],
                        'focus': item['focus'],
                        'frames': n,
                        'offset': (
                            min(cap - n, max(0, mark['first'] - 2))
                            if mark
                            else round((cap - n) * item['position'] / 100)
                        )
                        / 30,
                    }
                    for item, cap, n, mark in zip(cuts, sizes, spans, anchors)
                ]
            )
        except (KeyError, ValueError, TypeError) as error:
            errors.append(f'第 {slot["line"]} 句：{error}')
    if errors:
        raise ValueError('；'.join(errors))
    return output


def checked_framing(value):
    """Top-left and size, in percentages of the source image."""
    if (
        not isinstance(value, list)
        or len(value) != 3
        or any(type(x) is not int for x in value)
    ):
        raise ValueError('取景应为 [左,上,尺寸] 的整数百分比')
    x, y, size = value
    if not (40 <= size <= 100 and 0 <= x <= 100 - size and 0 <= y <= 100 - size):
        raise ValueError('取景窗口越过原画边界或放大过多')
    return value


def resolve_timeline(plan, clock, shots, *, all_roles=None):
    cast = plan.get('cast')
    roles = (
        set(all_roles) if all_roles is not None else {line['role'] for line in clock}
    )
    if (
        not isinstance(cast, dict)
        or set(cast) != roles
        or not all(isinstance(actor, str) and actor.strip() for actor in cast.values())
    ):
        raise ValueError(f'请把每个配音角色绑定到具体外观：{sorted(roles)}')
    if len({actor.strip() for actor in cast.values()}) != len(roles):
        raise ValueError('不能把两个角色绑定到相同的演员')
    lines = plan.get('lines')
    if not isinstance(lines, list) or len(lines) != len(clock):
        raise ValueError(f'请依序提交全部 {len(clock)} 句的镜头')
    allowed = roles | {'双人', '货品', '@action', '@ensemble', '@setting'}
    result = []
    cursor = 0
    for slot, cuts in zip(clock, lines):
        remaining = slot['frames']
        if not isinstance(cuts, list) or not cuts:
            raise ValueError(f'第{slot["line"]}句没有镜头')
        for i, cut in enumerate(cuts):
            if not isinstance(cut, dict) or cut.get('shot') not in shots:
                raise ValueError(f'第{slot["line"]}句须选已查过的源镜头')
            key = cut['shot']
            offset = cut.get('offset', 0)
            n = cut.get('frames', remaining if i + 1 == len(cuts) else None)
            if type(n) is not int or not 1 <= n <= remaining:
                raise ValueError(
                    f'第{slot["line"]}句 {key} 可分配 {remaining} 帧，请校正 frames'
                )
            if (
                type(offset) not in (float, int)
                or not math.isfinite(offset)
                or offset < 0
            ):
                raise ValueError(f'{key} 需要非负且有限的段内入点')
            if offset + n / 30 > shots[key]['seconds'] + 1e-7:
                raise ValueError(
                    f'第{slot["line"]}句 {key} 在入点 {offset} 后放不下 {n} 帧，'
                    f'源长 {shots[key]["seconds"]} 秒。请改入点或分镜。'
                )
            if cut.get('focus') not in allowed:
                raise ValueError(f'{key} 的画面主体应为 {sorted(allowed)} 之一')
            result.append(
                {
                    'line': slot['line'],
                    'speaker': slot['role'],
                    'shot': key,
                    'focus': cut['focus'],
                    'offset': offset,
                    **(
                        {'framing': checked_framing(cut['framing'])}
                        if 'framing' in cut
                        else {}
                    ),
                    'frames': n,
                    'start_frame': cursor,
                    'end_frame': cursor + n,
                }
            )
            remaining -= n
            cursor += n
        if remaining:
            raise ValueError(f'第{slot["line"]}句还差 {remaining} 帧')
    return result


def bind_recording(session, clock, audio):
    from omni_story.library.media import sha256_file

    from .media import duration

    if sha256_file(audio) != clock.get('audio_sha'):
        raise ValueError('音频指纹与逐句时钟不一致')
    cursor = 0
    for index, row in enumerate(clock['lines'], 1):
        if (
            row['line'] != index
            or row['start_frame'] != cursor
            or type(row['frames']) is not int
            or row['frames'] < 1
            or row['end_frame'] != cursor + row['frames']
            or not row.get('role')
        ):
            raise ValueError(f'第 {index} 句的角色或时间范围无效')
        cursor = row['end_frame']
    if (
        not cursor
        or cursor != clock['frames']
        or abs(duration(audio) - cursor / 30) > 1 / 30
    ):
        raise ValueError('逐句时钟与录音时长不同')
    with session.lock(), session.db:
        old = session.get('redub_clock')
        if old is None and (session.get('edit') or session.get('final')):
            raise ValueError('已有其他剪辑，请用新会话绑定录音')
        if old is not None and old != clock:
            raise ValueError('恢复任务须使用已经绑定的录音和逐句时钟')
        session.put('redub_clock', clock)
        session.put('redub_audio', str(audio.resolve()))


def render_locked(session, footage, *, timeline=None):
    from pathlib import Path

    from omni_story.library.media import sha256_file

    from . import media
    from .session import digest

    clock = session.get('redub_clock')
    if timeline is None:
        timeline = session.get('redub_timeline')
    if not clock or not timeline:
        raise ValueError('请先在固定录音上锁定画面')
    audio = Path(session.get('redub_audio'))
    if sha256_file(audio) != clock['audio_sha']:
        raise ValueError('固定录音已变化')
    folder = session.root / 'renders' / digest([clock, timeline])
    folder.mkdir(parents=True, exist_ok=True)
    film = folder / 'film.mp4'
    previous = session.get('preview')
    if (
        previous
        and previous.get('path') == str(film)
        and film.is_file()
        and sha256_file(film) == previous['sha256']
    ):
        return previous
    names = []
    cuts = []
    for i, row in enumerate(timeline):
        shot = footage.shot(row['shot'])
        start = shot['start'] + row['offset']
        frames = row['frames']
        dest = folder / f'cut{i}.mp4'
        crop = ''
        if 'framing' in row:
            x, y, size = checked_framing(row['framing'])
            crop = f'crop=iw*{size}/100:ih*{size}/100:iw*{x}/100:ih*{y}/100,'
        media.ff(
            '-ss',
            f'{start:.7f}',
            '-i',
            shot['source'],
            '-vf',
            crop + 'scale=960:540,setsar=1,setpts=PTS-STARTPTS,fps=30,format=yuv420p',
            '-frames:v',
            frames,
            '-an',
            '-c:v',
            'libx264',
            '-threads',
            2,
            '-preset',
            'veryfast',
            '-crf',
            17,
            dest,
        )
        count = int(
            media.run(
                [
                    'ffprobe',
                    '-v',
                    'error',
                    '-show_entries',
                    'stream=nb_frames',
                    '-of',
                    'csv=p=0',
                    dest,
                ]
            )
        )
        if count != frames:
            raise ValueError(f'{row["shot"]} 实际 {count} 帧，剪辑需要 {frames} 帧')
        names.append(f"file '{dest.name}'")
        cuts.append(
            dict(
                **row,
                source_start=start,
                source_end=start + frames / 30,
                source_sha=shot['source_sha'],
                source_id=shot['shot'],
            )
        )
    (folder / 'parts.txt').write_text('\n'.join(names) + '\n')
    codec = media.run(
        [
            'ffprobe',
            '-v',
            'error',
            '-select_streams',
            'a:0',
            '-show_entries',
            'stream=codec_name',
            '-of',
            'csv=p=0',
            audio,
        ]
    ).strip()
    part = folder / 'film.part.mp4'
    media.ff(
        '-f',
        'concat',
        '-safe',
        1,
        '-i',
        'parts.txt',
        '-i',
        audio,
        '-map',
        '0:v:0',
        '-map',
        '1:a:0',
        '-vf',
        'setpts=N/(30*TB)',
        '-r',
        30,
        '-c:v',
        'libx264',
        '-threads',
        2,
        '-crf',
        17,
        '-c:a',
        'copy' if codec == b'aac' else 'aac',
        '-movflags',
        '+faststart',
        part,
        cwd=folder,
    )
    media.ff('-xerror', '-i', part, '-map', '0:v', '-map', '0:a', '-f', 'null', '-')
    actual_frames = int(
        media.run(
            [
                'ffprobe',
                '-v',
                'error',
                '-select_streams',
                'v:0',
                '-show_entries',
                'stream=nb_frames',
                '-of',
                'csv=p=0',
                part,
            ]
        )
    )
    if actual_frames != clock['frames']:
        raise ValueError('导出帧数与固定录音时钟不符')
    part.replace(film)
    sha = sha256_file(film)
    return {
        'path': str(film),
        'preview': str(film),
        'sha256': sha,
        'preview_sha256': sha,
        'full_decode': True,
        'seconds': media.duration(film),
        'lines': len(clock['lines']),
        'shots': len(cuts),
        'frames': clock['frames'],
        'cuts': cuts,
    }
