"""Produce bounded viewing proxies and mix the edit against actual speech durations."""

import json
import math
import subprocess
import wave
from pathlib import Path

from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from .session import digest


def run(args, timeout=240, cwd=None):
    process = subprocess.run(
        list(map(str, args)), capture_output=True, timeout=timeout, cwd=cwd, check=False
    )
    if process.returncode:
        raise RuntimeError(process.stderr.decode(errors='replace')[-1600:])
    return process.stdout


def ff(*args, cwd=None):
    return run(
        [
            'ffmpeg',
            '-nostdin',
            '-v',
            'error',
            '-y',
            '-filter_complex_threads',
            '1',
            '-filter_threads',
            '1',
            '-threads',
            '2',
            *args,
        ],
        cwd=cwd,
    )


def duration(path):
    return float(
        run(
            [
                'ffprobe',
                '-v',
                'error',
                '-show_entries',
                'format=duration',
                '-of',
                'csv=p=0',
                path,
            ]
        )
    )


def proxy(source, start, end, dest, masks=(), *, fps=8, silent=False):
    if not 0 <= start < end or end - start < 0.15:
        raise ValueError('观看起止时间无效')
    # The vision endpoint expects at least a second even for a short reaction.
    graph = masked_graph(640, 360, masks, end - start)
    graph += f';[picture]fps={fps},tpad=stop_mode=clone:stop_duration=1[video]'
    tmp = dest.with_suffix('.part.mp4')
    ff(
        '-ss',
        f'{start:.5f}',
        '-t',
        str(end - start),
        '-i',
        source,
        '-filter_complex',
        graph,
        '-map',
        '[video]',
        *(['-an'] if silent else ['-map', '0:a:0?']),
        '-t',
        str(max(1.1, end - start)),
        '-threads',
        '2',
        '-c:v',
        'libx264',
        '-preset',
        'veryfast',
        '-crf',
        '27',
        '-c:a',
        'aac',
        '-b:a',
        '48k',
        tmp,
    )
    if tmp.stat().st_size >= 8_000_000:
        raise ValueError('观看片段过长，请缩短起止秒数')
    tmp.replace(dest)


def masked_graph(w, h, masks, span):
    from omni_story.library.render import mosaic_layers

    regions = [
        dict(r, start_s=0, end_s=span + 1, opacity=0.96, block_px=max(15, w // 30))
        for r in masks
    ]
    return ';'.join(
        [
            f'[0:v]scale={w}:{h},setsar=1,setpts=PTS-STARTPTS[mosaic0]',
            *mosaic_layers(regions, w, h, 0),
            f'[mosaic{len(regions)}]null[picture]',
        ]
    )


def proxy_streams(clip):
    return json.loads(run(['ffprobe','-v','error','-show_entries','stream=codec_type,nb_frames','-of','json',clip]))['streams']


def view(root, config, source, start, end, question, masks=(), *, fps=8, silent=False):
    spec = {
        'source': str(source),
        'identity': [source.stat().st_size, source.stat().st_mtime_ns],
        'start': start,
        'end': end,
        'masks': masks,
        'question': question,
        'model': 'glm-5.3-flash',
    }
    sampling = {'fps': fps} if fps != 8 else {}
    if silent:
        sampling['silent'] = True
    spec.update(sampling)
    folder = root / 'vision' / digest(spec)
    folder.mkdir(parents=True, exist_ok=True)
    result = folder / 'received.json'
    if result.is_file():
        return json.loads(result.read_text())
    started = folder / 'submitted.json'
    provider_reply = folder / 'provider.json'
    if not provider_reply.is_file():
        if started.is_file():
            raise RuntimeError(
                '已有同一视觉请求的提交回执，结果未确认。先核对回执，避免重复发送。'
            )
        media = folder / 'clip.mp4'
        proxy(source, start, end, media, masks, **sampling)
        request = {
            'name': 'analyze_video',
            'arguments': {'video_source': str(media), 'prompt': question},
        }
        write_json(folder / 'request.json', request)
        write_json(started, {'media_sha256': sha256_file(media)})
        run(
            [
                'node',
                Path(__file__).with_name('visual_client.mjs'),
                config['mcp_package_root'],
                folder / 'request.json',
            ],
            timeout=630,
        )
    reply = json.loads(provider_reply.read_text())
    answer = '\n'.join(
        item.get('text', '')
        for item in reply.get('content', [])
        if item.get('type') == 'text'
    ).strip()
    if reply.get('isError') or not answer:
        write_json(folder / 'error.json', {'message': answer[:700]})
        raise RuntimeError('视觉服务返回错误 ' + answer[:450])
    clip = folder / 'clip.mp4'
    streams = proxy_streams(clip)
    value = {'observation': answer, 'observation_id': folder.name, 'media': {
        'sha256': sha256_file(clip), 'source_seconds': [start,end], 'proxy_fps':fps,
        'proxy_frames': next((int(s['nb_frames']) for s in streams if s['codec_type']=='video' and s.get('nb_frames','').isdigit()),None),
        'has_audio': any(s['codec_type']=='audio' for s in streams), 'provider_sampled_frames':'unknown'}}
    write_json(result, value)
    return value


def dub_lines(root, edit, shots):
    from omni_story.library.audio_render import SAMPLE_RATE, _wav
    from omni_story.library.character_voice import CharacterVoices

    service = CharacterVoices(root / 'voices')
    service.reuse_folders = [service.folder]
    voices = {}
    for role, binding in edit['cast'].items():
        voice = binding['voice']
        if binding.get('sample'):
            shot = shots[binding['sample']]
            folder = (
                root
                / 'voice_samples'
                / digest([shot['source_sha'], shot['start'], shot['end']])
            )
            folder.mkdir(parents=True, exist_ok=True)
            service_voice = CharacterVoices(folder)
            voice = service_voice.enroll(
                binding['actor'], shot['source'], [(shot['start'], shot['end'])]
            )
        voices[role] = voice
    speech = []
    for i, row in enumerate(edit['lines'], 1):
        spec = {'line_id': 'L' + str(i), 'text': row['text'], 'role': row['role']}
        voice = voices[spec['role']]
        key = digest([voice, spec['text']])
        path = root / 'voices' / (key + '.wav')
        if not path.is_file():
            samples = service.render_line(spec, voice)
            tmp = path.with_suffix('.part.wav')
            _wav(tmp, samples)
            tmp.replace(path)
        with wave.open(str(path)) as wav:
            if (
                wav.getframerate() != SAMPLE_RATE
                or wav.getnframes() < 0.12 * SAMPLE_RATE
            ):
                raise ValueError('配音产物缺失或无法解码 ' + str(i))
            seconds = wav.getnframes() / SAMPLE_RATE
        speech.append(
            {
                'text': row['text'],
                'role': row['role'],
                'voice': voice,
                'path': str(path),
                'seconds': seconds,
                'sha256': sha256_file(path),
            }
        )
    return speech


def ass_text(lines):
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Film,Noto Sans CJK SC,43,&H00FFFFFF,&H00FFFFFF,&H00121212,&H66000000,-1,0,0,0,100,100,0,0,1,3,0,2,45,45,42,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def stamp(frame):
        cs = round(frame * 100 / 30)
        return (
            f'{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}'
        )

    return header + ''.join(
        f'Dialogue: 0,{stamp(a)},{stamp(b)},Film,,0,0,0,,{t}\n' for a, b, t in lines
    )


def line_frames(speech):
    return [
        math.ceil((audio['seconds'] + (0.32 if i == len(speech) else 0.13)) * 30)
        for i, audio in enumerate(speech, 1)
    ]


def shot_frames(frames, count, index):
    return round((index + 1) * frames / count) - round(index * frames / count)


def adjacent_source_replays(edit, shots, speech):
    """Report source frames played in both adjacent cuts, including within a single line."""
    previous = None
    warnings = []
    for number, (row, frames) in enumerate(zip(edit['lines'], line_frames(speech)), 1):
        keys = row['shots']
        for j, key in enumerate(keys):
            shot = shots[key]
            offset = row.get('offsets', [0] * len(keys))[j]
            start = shot['start'] + offset
            stop = min(shot['end'], start + shot_frames(frames, len(keys), j) / 30)
            if previous and shot['source_sha'] == previous['source']:
                overlap = min(stop, previous['stop']) - max(start, previous['start'])
                if overlap >= 1 / 30 - 1e-7:
                    warnings.append(
                        {
                            'lines': [previous['line'], number],
                            'shots': [previous['key'], key],
                            'shared_source_s': round(overlap, 3),
                        }
                    )
            previous = {
                'line': number,
                'key': key,
                'source': shot['source_sha'],
                'start': start,
                'stop': stop,
            }
    return warnings


def render(root, edit, shots, speech):
    folder = root / 'renders' / digest([edit, shots, [s['sha256'] for s in speech], 2])
    folder.mkdir(parents=True, exist_ok=True)
    master, preview = folder / 'film.mp4', folder / 'preview.mp4'
    receipt = folder / 'render.json'
    if receipt.is_file():
        saved = json.loads(receipt.read_text())
        if (
            sha256_file(master) != saved['sha256']
            or sha256_file(preview) != saved['preview_sha256']
        ):
            raise RuntimeError('导出文件指纹与回执不符')
        return saved
    clock, captions, segments, audios = 0, [], [], []
    for i, (line, audio, frames) in enumerate(
        zip(edit['lines'], speech, line_frames(speech)), 1
    ):
        if sha256_file(audio['path']) != audio['sha256']:
            raise RuntimeError('配音文件指纹与回执不符')
        keys = line['shots']
        if len(keys) > frames:
            raise ValueError('一句台词的镜头数超过画面帧数')
        for j, key in enumerate(keys):
            shot = shots[key]
            n = shot_frames(frames, len(keys), j)
            dest = folder / f'shot_{i}_{j}.mp4'
            offset = line['offsets'][j] if 'offsets' in line else 0
            available = (
                shot['end'] - shot['start'] - offset if offset else shot['seconds']
            )
            graph = masked_graph(1280, 720, shot['masks'], available)
            graph += f';[picture]fps=30,tpad=stop_mode=clone:stop_duration={n / 30 + 0.1:.4f},format=yuv420p[v]'
            ff(
                '-ss',
                shot['start'] + offset,
                '-t',
                min(available, n / 30 + 0.06),
                '-i',
                shot['source'],
                '-filter_complex',
                graph,
                '-map',
                '[v]',
                '-frames:v',
                n,
                '-an',
                '-c:v',
                'libx264',
                '-threads',
                '2',
                '-preset',
                'veryfast',
                '-crf',
                '19',
                dest,
            )
            segments.append(dest.name)
        sound = folder / f'sound_{i}.wav'
        ff(
            '-i',
            audio['path'],
            '-af',
            f'apad,atrim=end_sample={frames * 1600}',
            '-ar',
            '48000',
            '-ac',
            '2',
            '-c:a',
            'pcm_s16le',
            sound,
        )
        audios.append(sound.name)
        captions.append((clock, clock + frames, line['text']))
        clock += frames
    for fname, items in [('video.list', segments), ('sound.list', audios)]:
        (folder / fname).write_text(''.join("file '" + p + "'\n" for p in items))
    (folder / 'captions.ass').write_text(ass_text(captions))
    ff(
        '-f',
        'concat',
        '-safe',
        '1',
        '-i',
        'video.list',
        '-f',
        'concat',
        '-safe',
        '1',
        '-i',
        'sound.list',
        '-map',
        '0:v',
        '-map',
        '1:a',
        '-vf',
        'ass=captions.ass',
        '-c:v',
        'libx264',
        '-threads',
        '2',
        '-preset',
        'veryfast',
        '-crf',
        '18',
        '-c:a',
        'aac',
        '-b:a',
        '160k',
        '-movflags',
        '+faststart',
        'film.part.mp4',
        cwd=folder,
    )
    ff(
        '-i',
        folder / 'film.part.mp4',
        '-vf',
        'scale=640:360',
        '-c:v',
        'libx264',
        '-threads',
        '2',
        '-crf',
        '26',
        '-c:a',
        'aac',
        '-b:a',
        '64k',
        folder / 'preview.part.mp4',
    )
    ff(
        '-xerror',
        '-i',
        folder / 'film.part.mp4',
        '-map',
        '0:v',
        '-map',
        '0:a',
        '-f',
        'null',
        '-',
    )
    (folder / 'film.part.mp4').replace(master)
    (folder / 'preview.part.mp4').replace(preview)
    value = {
        'path': str(master),
        'preview': str(preview),
        'sha256': sha256_file(master),
        'preview_sha256': sha256_file(preview),
        'seconds': duration(master),
        'frames': clock,
        'lines': len(speech),
        'shots': len(segments),
        'full_decode': True,
    }
    write_json(receipt, value)
    return value


def audition(root, config, cuts, stage):
    """View the proposed source intervals in order, without dialogue or story cues."""
    key = digest(
        [(s['source_sha'], s['start'] + off, n, s['masks']) for s, off, n in cuts]
    )
    folder = root / 'auditions' / key
    folder.mkdir(parents=True, exist_ok=True)
    clip = folder / 'silent.mp4'
    if not clip.exists():
        names = []
        for i, (shot, offset, frames) in enumerate(cuts):
            name = f'part{i}.mp4'
            names.append(f"file '{name}'")
            graph = masked_graph(640, 360, shot['masks'], frames / 30)
            ff(
                '-ss',
                shot['start'] + offset,
                '-i',
                shot['source'],
                '-filter_complex',
                graph + ';[picture]fps=30,format=yuv420p[v]',
                '-map',
                '[v]',
                '-an',
                '-frames:v',
                frames,
                '-c:v',
                'libx264',
                '-threads',
                '2',
                folder / name,
            )
        (folder / 'parts.txt').write_text('\n'.join(names) + '\n')
        ff(
            '-f',
            'concat',
            '-safe',
            '1',
            '-i',
            'parts.txt',
            '-c',
            'copy',
            'silent.part.mp4',
            cwd=folder,
        )
        (folder / 'silent.part.mp4').replace(clip)
    question = (
        '只描述实际看到的地点、双方位置、手上物件和依次发生的动作。看不清请标明。'
        if stage == 'scene'
        else '只按先后描述画面中各人的外观、嘴是否可见，谁先张开、合上或保持原状。'
        '微笑、眨眼和身体移动分别记录；分辨不了就说看不清。'
    )
    ranges = []
    start = 0
    for _, _, frames in cuts:
        ranges.append([start, start + frames])
        start += frames
    boundaries = '、'.join(
        f'第{i}段[{a / 30:.3f},{b / 30:.3f})秒' for i, (a, b) in enumerate(ranges, 1)
    )
    question += f' 小样剪点为{boundaries}。每段单独回答，只比较该段内部的变化。'
    reply = view(
        root,
        config,
        clip,
        0,
        duration(clip),
        question,
        fps=30 if stage == 'dialogue' else 8,
    )
    return {**reply, 'montage_frame_ranges_30fps': ranges}
