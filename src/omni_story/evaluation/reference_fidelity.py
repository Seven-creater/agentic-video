"""Independent reference-fidelity evaluation of a finished A-line film.

The film is made by GLM; the judge here is a different omni-modal model (Qwen-Omni via
DashScope), so the generator never grades itself. Three questions, each answered from what
the judge actually sees and hears, plus deterministic technical checks:

1. story   - does a viewer who never saw the reference recover the same story?
             (reference card, blind card of the film, then a text-only match)
2. picture - line by line, does the film's picture do the same job as the reference at that
             moment (place function, who faces whom, action/emotion)? appearance is not compared,
             the material library is animation and is expected to look different.
3. script & mouth - is the adapted line faithful to the reference lines it replaces, is it
             heard clearly (ASR), and when it is spoken on screen, is the speaker visible with a
             moving (or concealed) mouth and nobody else talking?

No single pass/fail is decided here: per-axis scores and evidence are reported, and user
verdicts can be stored next to them for calibration.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

POLICY = 'reference_fidelity_v1'
MODEL = 'qwen3.8-omni-flash'
VIDEO_FPS = 2
STATES3 = ('yes', 'partial', 'no')
POINTS = {'yes': 1.0, 'partial': .5, 'no': 0.0, 'kept': 1.0, 'lost': 0.0,
          'covered': 1.0, 'missing': 0.0, 'contradicted': 0.0}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args)], check=True,
                   capture_output=True, timeout=600)


def probe(path):
    data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                                               '-of', 'json', str(path)]))
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    a, b = video['avg_frame_rate'].split('/')
    return dict(duration=float(data['format']['duration']), width=video['width'], height=video['height'],
                fps=round(float(a) / float(b), 3), audio=any(s['codec_type'] == 'audio' for s in data['streams']))


# ---------------------------------------------------------------- media for the judge

def proxy(src, dest, start=None, duration=None):
    """Small, judge-sized copy with sound (inline requests are limited to ~10 MB)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file():
        cut = (['-ss', f'{start:.3f}', '-t', f'{duration:.3f}'] if start is not None else [])
        ffmpeg(*cut, '-i', src, '-vf', 'scale=640:-2,fps=10', '-c:v', 'libx264', '-crf', 30,
               '-preset', 'veryfast', '-c:a', 'aac', '-b:a', '64k', '-ac', 1, dest)
    return dest


MIN_CLIP_S = 2.0


def widen(span, duration):
    a, b = span
    pad = max(0.0, MIN_CLIP_S - (b - a)) / 2
    a, b = max(0.0, a - pad), min(duration, b + pad)
    if b - a < MIN_CLIP_S:
        a, b = (max(0.0, b - MIN_CLIP_S), b) if a > 0 else (a, min(duration, a + MIN_CLIP_S))
    return a, b


def side_by_side(reference, ref_span, film, film_span, dest):
    """Left: reference moment; right: film moment with the film's own voice. The shorter side
    holds its last frame so both play for the same time."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        return dest
    # The judge rejects very short videos (马冬梅 "大爷！" is 0.3 s): widen both moments
    # symmetrically to at least MIN_CLIP_S of context, kept inside each file.
    (rs, re_), (fs, fe) = widen(ref_span, probe(reference)['duration']), widen(film_span, probe(film)['duration'])
    rd, fd = re_ - rs, fe - fs
    total = min(12.0, max(rd, fd))
    graph = (f'[0:v]trim=start={rs:.3f}:duration={min(rd, total):.3f},setpts=PTS-STARTPTS,scale=-2:360,'
             f'tpad=stop_mode=clone:stop_duration={total:.3f},trim=duration={total:.3f}[l];'
             f'[1:v]trim=start={fs:.3f}:duration={min(fd, total):.3f},setpts=PTS-STARTPTS,scale=-2:360,'
             f'tpad=stop_mode=clone:stop_duration={total:.3f},trim=duration={total:.3f}[r];'
             f'[l][r]hstack=inputs=2,fps=10[v];'
             f'[1:a]atrim=start={fs:.3f}:duration={min(fd, total):.3f},asetpts=PTS-STARTPTS,'
             f'apad=whole_dur={total:.3f}[a]')
    ffmpeg('-i', reference, '-i', film, '-filter_complex', graph, '-map', '[v]', '-map', '[a]',
           '-c:v', 'libx264', '-crf', 30, '-preset', 'veryfast', '-c:a', 'aac', '-b:a', '64k', '-ac', 1, dest)
    return dest


# ---------------------------------------------------------------- the judge

class PaidCallsDisabled(RuntimeError):
    pass


class OmniJudge:
    """One request per question, recorded without media bytes; an identical request is never paid twice.
    Transport failures are not resent (project rule); a reply that fails validation gets one repair."""

    def __init__(self, home, folder, *, paid):
        self.folder = Path(folder) / 'calls'
        self.paid = paid
        self.key = os.environ.get('DASHSCOPE_API_KEY') or read(Path(home) / 'credentials.json').get('DASHSCOPE_API_KEY', '')
        self.endpoint = os.environ.get('DASHSCOPE_BASE_URL', 'https://dashscope.aliyuncs.com/compatible-mode/v1').rstrip('/') + '/chat/completions'
        self.usage = []

    def _post(self, payload):
        if not self.paid:
            raise PaidCallsDisabled('paid judge calls are disabled (pass --paid)')
        if not self.key:
            raise ValueError('DASHSCOPE_API_KEY_missing')
        req = urllib.request.Request(self.endpoint, data=json.dumps(payload).encode(), method='POST',
                                     headers={'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json'})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                body = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f'judge_http_{e.code}:' + e.read().decode(errors='replace')[:500].replace(self.key, '[REDACTED]'))
        return body, round(time.monotonic() - started, 2)

    def ask(self, name, text, validate, *, media=(), tokens=4000):
        if 'json' not in text.lower():
            text = '只返回 JSON 对象。\n' + text
        media = [Path(m) for m in media]
        meta = dict(model=MODEL, text=text, media=[dict(name=m.name, sha256=sha256_file(m), bytes=m.stat().st_size) for m in media],
                    fps=VIDEO_FPS, tokens=tokens)
        record_path = self.folder / (name + '.json')
        if record_path.is_file():
            old = read(record_path)
            if old.get('request_sha256') == sha(meta) and 'value' in old:
                return old['value']
        content = [{'type': 'text', 'text': text}]
        for m in media:
            encoded = base64.b64encode(m.read_bytes()).decode('ascii')
            if len(encoded) >= 10_000_000:
                raise ValueError('inline_media_over_10mb:' + m.name)
            content.append({'type': 'video_url', 'video_url': {'url': 'data:;base64,' + encoded, 'fps': VIDEO_FPS}})
        messages = [{'role': 'user', 'content': content}]
        attempts = []
        for attempt in range(2):
            payload = dict(model=MODEL, messages=messages, temperature=0, max_tokens=tokens,
                           reasoning_effort='none', response_format={'type': 'json_object'})
            if media:
                payload['modalities'] = ['text']
            body, elapsed = self._post(payload)
            reply = body['choices'][0]['message']['content']
            self.usage.append(dict(name=name, attempt=attempt, usage=body.get('usage'), elapsed_s=elapsed))
            attempts.append(dict(reply=reply, usage=body.get('usage'), elapsed_s=elapsed))
            try:
                value = validate(json.loads(reply))
                write(record_path, dict(policy=POLICY, request_sha256=sha(meta), request=meta, attempts=attempts, value=value))
                return value
            except (ValueError, KeyError, TypeError) as error:
                attempts[-1]['error'] = str(error)[:500]
                messages = messages + [{'role': 'assistant', 'content': reply},
                                       {'role': 'user', 'content': '上次输出不合格：' + str(error)[:300] + '。只返回修正后的完整 JSON。'}]
        write(record_path, dict(policy=POLICY, request_sha256=sha(meta), request=meta, attempts=attempts, failed=True))
        raise ValueError(name + '_reply_invalid_after_repair')


# ---------------------------------------------------------------- prompts and checks

CARD_SCHEMA = ('返回 JSON：{"theme":"一句话主旨","characters":[{"id":"甲","role":"功能身份，如老板、店员","look":"可辨认的外观"}],'
               '"relationship":"人物关系","scenes":[{"id":"S1","start_s":0,"end_s":1,"setting":"场所及其功能","people":["甲"]}],'
               '"beats":[{"id":"B1","start_s":0,"end_s":1,"actor":"甲","target":"乙或null","kind":"request|refuse|explain|question|'
               'praise|order|reveal|react|action|ending|other","content":"说了或做了什么（意思）","visible":"画面上的关键动作或表情"}],'
               '"ending":"结尾落点或包袱"}。beats 按时间顺序，覆盖全部关键对白和动作，最多 20 条；秒数是这段视频自己的时间。')


def card_valid(duration):
    def valid(v):
        beats = v['beats']
        if not isinstance(beats, list) or not beats or len(beats) > 24:
            raise ValueError('beats 须为 1–24 条')
        ids = [b['id'] for b in beats]
        if len(set(ids)) != len(ids):
            raise ValueError('beat id 不能重复')
        for b in beats:
            if not (0 <= float(b['start_s']) <= float(b['end_s']) <= duration + .5) or not str(b.get('content', '')).strip():
                raise ValueError(f"{b['id']} 的时间须在 0–{duration:.1f} 秒内且写明 content")
        for k in ('theme', 'relationship', 'ending'):
            if not str(v.get(k, '')).strip():
                raise ValueError(k + ' 不能为空')
        return v
    return valid


def reference_card(judge, reference, work):
    clip = proxy(reference, work / 'media' / 'reference.mp4')
    text = '你在看一段短视频（带原声）。像剪辑师拆片一样，客观写出它讲了什么，只写看到和听到的，不评价好坏。' + CARD_SCHEMA
    return judge.ask('reference_card', text, card_valid(probe(clip)['duration']), media=[clip], tokens=6000)


def blind_card(judge, film, work):
    clip = proxy(film, work / 'media' / 'film.mp4')
    text = ('你在看一段短视频（带配音）。只按这段视频本身看到和听到的，客观写出它讲了什么，不评价好坏，'
            '不要猜它改编自什么。' + CARD_SCHEMA)
    return judge.ask('film_blind_card', text, card_valid(probe(clip)['duration']), media=[clip], tokens=6000)


def match_valid(ref):
    ids = [b['id'] for b in ref['beats']]

    def valid(v):
        rows = v['beats']
        if [r['ref'] for r in rows] != ids:
            raise ValueError('beats 须按参考顺序逐条对应：' + str(ids))
        for r in rows:
            if r['status'] not in ('covered', 'partial', 'missing', 'contradicted'):
                raise ValueError(r['ref'] + ' 的 status 只能是 covered/partial/missing/contradicted')
        for k in ('relationship', 'ending', 'theme'):
            if v[k] not in ('kept', 'partial', 'lost'):
                raise ValueError(k + ' 只能是 kept/partial/lost')
        if not isinstance(v.get('extra_confusions', []), list):
            raise ValueError('extra_confusions 须为数组')
        return v
    return valid


def story_match(judge, ref, film):
    text = ('下面是同一个故事的两份拆片。A 是参考原片；B 是用动画素材改编的成片，由一位没看过参考的观众写出。'
            '改编可以换人物外观、地点外观和具体说法，但应保留参考的主旨、人物关系、关键情节的先后和结尾落点。'
            '逐条判断 A 的每个 beat 在 B 里：covered（意思和作用都在）、partial（有但弱化或缺一半）、missing、'
            'contradicted（出现相反的事）；out 填对应的 B beat id。另判 relationship、ending、theme 是 kept/partial/lost，'
            'extra_confusions 列出 B 里会让观众误解故事的内容。返回 JSON：{"beats":[{"ref":"B1","status":"covered","out":["B2"],'
            '"note":"依据"}],"relationship":"kept","ending":"kept","theme":"kept","extra_confusions":[]}。\nA='
            + json.dumps(ref, ensure_ascii=False) + '\nB=' + json.dumps(film, ensure_ascii=False))
    return judge.ask('story_match', text, match_valid(ref), tokens=6000)


def story_score(match):
    beats = sum(POINTS[r['status']] for r in match['beats']) / len(match['beats'])
    return round(100 * (.6 * beats + .15 * POINTS[match['relationship']] + .15 * POINTS[match['ending']]
                        + .1 * POINTS[match['theme']]), 1)


def line_valid(on_screen):
    def valid(v):
        pic = v['picture']
        for k in ('setting', 'people', 'action'):
            if pic[k] not in STATES3:
                raise ValueError(f'picture.{k} 只能是 yes/partial/no')
        if not str(pic.get('evidence', '')).strip():
            raise ValueError('picture.evidence 须写实际画面依据')
        if v['heard'] not in STATES3:
            raise ValueError('heard 只能是 yes/partial/no')
        if on_screen:
            if v['speaker_visible'] not in ('yes', 'no', 'unclear') or v['mouth'] not in ('yes', 'no', 'concealed', 'unclear') \
                    or v['other_mouth'] not in ('yes', 'no'):
                raise ValueError('speaker_visible/mouth/other_mouth 取值不合法')
        return v
    return valid


def line_check(judge, reference, film, line, ref_span, cast, work):
    clip = side_by_side(reference, ref_span, film, (line['start_s'], line['end_s']), work / 'media' / f"line_{line['id']}.mp4")
    who = cast.get(line.get('role')) or line.get('role') or '说话人'
    if line.get('on_screen', True):
        mouth = ('2 speaker_visible：说话人此刻是否在右边画面里 yes/no/unclear；3 mouth：说话人说这句时嘴是否开合 '
                 'yes/no/concealed（被面具或造型挡住、本来就动不了）/unclear；4 other_mouth：右边画面里其他人是否也在明显动嘴（说话或吃东西）yes/no；')
        schema = '"speaker_visible":"yes","mouth":"yes","other_mouth":"no",'
    else:
        mouth = '这句在参考里本来就是画外音，说话人可以不在画面里，不判断口型；'
        schema = ''
    text = (f'左半边是参考原片的这一刻，右半边是用动画素材改编的成片同一句（声音是成片配音）。成片这句台词是「{line["text"]}」，'
            f'说话人是{who}。不比较外观（素材是动画，本来就不像），只看画面的作用。判断右半边：'
            '1 picture：和左边相比，setting 场所功能、people 在场的人和谁对谁、action 动作或情绪是否对得上，各填 yes/partial/no，evidence 写实际画面依据；'
            + mouth + '5 heard：右边听到的是否就是这句台词 yes/partial/no。返回 JSON：{"picture":{"setting":"yes","people":"yes",'
            '"action":"partial","evidence":"..."},' + schema + '"heard":"yes","note":"..."}')
    return judge.ask('line_' + line['id'], text, line_valid(line.get('on_screen', True)), media=[clip], tokens=2000)


def script_check(judge, rows):
    ids = [r['id'] for r in rows]

    def valid(v):
        got = v['lines']
        if [r['id'] for r in got] != ids or any(r['meaning'] not in STATES3 for r in got):
            raise ValueError('lines 须按顺序覆盖 ' + str(ids) + '，meaning 只能是 yes/partial/no')
        return v
    text = ('下面每一行是改编成片的一句台词，和它替换的参考原句。成片是用另一套动画素材重新演的，改编可以换说法、换称呼，'
            '也可以把专有名词、商品、规格、数字换成改编故事里的对应物，只要它在对话里起同样的作用（比如原句用某个规格当进货底线，'
            '改编换成另一个规格也当底线，算保留）。要判断的是这句在对话里的作用（请求、拒绝、解释、质疑、夸奖、吩咐、包袱等）'
            '和推动情节的信息是否还在。逐行判断 meaning：yes/partial/no，并写 note。'
            '返回 JSON：{"lines":[{"id":"l1","meaning":"yes","note":"..."}]}。\n' + json.dumps(rows, ensure_ascii=False))
    return judge.ask('script_meaning', text, valid, tokens=3000)


def lipsync_pass(v):
    return (v['speaker_visible'] == 'yes' and v['mouth'] in ('yes', 'concealed') and v['other_mouth'] == 'no'
            and v['heard'] != 'no')


# ---------------------------------------------------------------- deterministic checks

def technical(film, reference):
    f, r = probe(film), probe(reference)
    log = subprocess.run(['ffmpeg', '-nostdin', '-v', 'info', '-i', str(film), '-vf',
                          'blackdetect=d=0.5:pix_th=0.10,freezedetect=n=0.003:d=1.5', '-an', '-f', 'null', '-'],
                         capture_output=True, text=True, timeout=600).stderr
    black = sum(float(x) for x in re.findall(r'black_duration:([\d.]+)', log))
    freeze = sum(float(x) for x in re.findall(r'freeze_duration: ([\d.]+)', log))
    return dict(film=f, reference=r, duration_ratio=round(f['duration'] / r['duration'], 2),
                landscape_1280x720=(f['width'], f['height']) == (1280, 720), black_s=round(black, 2),
                frozen_s=round(freeze, 2))


def cer(a, b):
    a, b = [re.sub(r'[\W_]+', '', s) for s in (a, b)]
    if not a:
        return 1.0 if b else 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return round(prev[-1] / len(a), 3)


def asr_check(film, lines, model_dir, work):
    """Can a listener hear the script? Local Whisper, no paid call."""
    out = work / 'asr.json'
    if out.is_file():
        return read(out)
    from faster_whisper import WhisperModel
    model = WhisperModel(str(model_dir), device='cpu', compute_type='int8', cpu_threads=1)
    segments, _ = model.transcribe(str(film), language='zh', word_timestamps=True, vad_filter=False)
    words = [(w.start, w.end, w.word) for s in segments for w in (s.words or [])]
    rows = []
    for line in lines:
        heard = ''.join(w for a, b, w in words if line['start_s'] <= (a + b) / 2 < line['end_s'])
        rows.append(dict(id=line['id'], script=line['text'], heard=heard, cer=cer(line['text'], heard)))
    value = dict(lines=rows, mean_cer=round(sum(r['cer'] for r in rows) / max(1, len(rows)), 3))
    write(out, value)
    return value


# ---------------------------------------------------------------- inputs and report

def load_inputs(creative, film_dir):
    from omni_story.library.approved_dialogue_preview import reference_path
    creative, film_dir = Path(creative), Path(film_dir)
    result = read(film_dir / 'dialogue_result.json')
    script = {l['line_id']: l for l in read(creative / 'dialogue_script.json')['lines']}
    state = read(creative / 'library_state.json')
    anchor = state['artifacts'].get('reference_turns_verified')
    turns = {l['line_id']: l for l in read(Path(anchor[-1]['path']))['lines']} if anchor else {}
    lock = read(creative / 'material_lock.json')
    cast = {}
    for scene in lock.get('scenes', []):
        for role, person in (scene.get('role_bindings') or {}).items():
            cast.setdefault(role, f"{role}（{person.get('appearance', '')}）")
    lines = []
    for row in result['audio_lines']:
        s = script.get(row['id'], {})
        refs = [turns[i] for i in s.get('reference_line_ids', []) if i in turns]
        span = (min(t['start_s'] for t in refs), max(t['end_s'] for t in refs)) if refs else None
        # Older previews (11-15/16) kept only timing in the result; text and visibility come from the draft.
        on_screen = row.get('on_screen')
        if on_screen is None:
            on_screen = any(turns.get(i, {}).get('on_screen', True) for i in s.get('reference_line_ids', [])) or not s.get('reference_line_ids')
        lines.append(dict(id=row['id'], text=row.get('text') or s.get('text', ''), role=s.get('role'), on_screen=on_screen,
                          start_s=row['start_s'], end_s=row['end_s'], ref_span=span,
                          ref_text=' '.join(t.get('text', '') for t in refs)))
    return reference_path(creative), Path(result['final_video']), lines, cast, result


def verified_turns(creative):
    """Verified reference turns from the nearest ledger that recorded them (resumed drafts keep them upstream)."""
    for folder in [Path(creative), *Path(creative).parents]:
        ledger = folder / 'library_state.json'
        if ledger.is_file():
            anchor = read(ledger).get('artifacts', {}).get('reference_turns_verified')
            if anchor:
                return {l['line_id']: l for l in read(Path(anchor[-1]['path']))['lines']}
        if folder.name == 'trials':
            break
    return {}


def load_manifest(path):
    """Films cut outside the standard preview (independent edits, mouth trials) describe themselves:
    {"reference","film","creative","lines":[{"id","start_s","end_s"}]}; text, role and the replaced
    reference lines come from the draft's own script."""
    m = read(path)
    creative = Path(m['creative'])
    script = {l['line_id']: l for l in read(creative / 'dialogue_script.json')['lines']}
    turns = verified_turns(creative)
    lock = read(creative / 'material_lock.json') if (creative / 'material_lock.json').is_file() else {}
    cast = {}
    for scene in lock.get('scenes', []):
        for role, person in (scene.get('role_bindings') or {}).items():
            cast.setdefault(role, f"{role}（{person.get('appearance', '')}）")
    lines = []
    for row in m['lines']:
        s = script[row['id']]
        refs = [turns[i] for i in s.get('reference_line_ids', []) if i in turns]
        span = (min(t['start_s'] for t in refs), max(t['end_s'] for t in refs)) if refs else None
        on_screen = row.get('on_screen')
        if on_screen is None:
            on_screen = any(t.get('on_screen', True) for t in refs) or not refs
        lines.append(dict(id=row['id'], text=s.get('text', ''), role=s.get('role'), on_screen=on_screen,
                          start_s=row['start_s'], end_s=row['end_s'], ref_span=span,
                          ref_text=' '.join(t.get('text', '') for t in refs)))
    return Path(m['reference']), Path(m['film']), lines, cast, dict(quality_status=m.get('program_quality_status'))


def evaluate(home, creative, film_dir, out, *, paid, asr_model=None, manifest=None):
    out = Path(out)
    reference, film, lines, cast, result = load_manifest(manifest) if manifest else load_inputs(creative, film_dir)
    judge = OmniJudge(home, out, paid=paid)
    report = dict(policy=POLICY, judge_model=MODEL, creative=str(creative), manifest=str(manifest) if manifest else None, film=str(film),
                  film_sha256=sha256_file(film), program_quality_status=result.get('quality_status'),
                  technical=technical(film, reference))
    if asr_model:
        report['asr'] = asr_check(film, lines, asr_model, out)
    ref = reference_card(judge, reference, out)
    blind = blind_card(judge, film, out)
    match = story_match(judge, ref, blind)
    report['story'] = dict(score=story_score(match), match=match, reference_card=ref, film_card=blind)
    meaning = script_check(judge, [dict(id=l['id'], film_line=l['text'], reference_lines=l['ref_text']) for l in lines if l['ref_text']])
    checks = {}
    for line in lines:
        if line['ref_span']:
            checks[line['id']] = line_check(judge, reference, film, line, line['ref_span'], cast, out)
    pic = [sum(POINTS[c['picture'][k]] for k in ('setting', 'people', 'action')) / 3 for c in checks.values()]
    onscreen = [l for l in lines if l['on_screen'] and l['id'] in checks]
    lips = [lipsync_pass(checks[l['id']]) for l in onscreen]
    report['picture'] = dict(score=round(100 * sum(pic) / max(1, len(pic)), 1), lines=len(pic))
    report['script'] = dict(score=round(100 * sum(POINTS[r['meaning']] for r in meaning['lines']) / max(1, len(meaning['lines'])), 1),
                            lines=meaning['lines'], mean_cer=(report.get('asr') or {}).get('mean_cer'))
    report['lipsync'] = dict(score=round(100 * sum(lips) / max(1, len(lips)), 1), on_screen_lines=len(lips),
                             passed=sum(lips), off_screen_lines=sum(1 for l in lines if not l['on_screen']))
    report['lines'] = [dict(l, check=checks.get(l['id'])) for l in lines]
    report['judge_usage'] = judge.usage
    write(out / 'report.json', report)
    (out / 'report.md').write_text(markdown(report), encoding='utf-8')
    return report


def markdown(r):
    t = r['technical']
    out = [f"# 参考对照测评（{r['judge_model']}）", '',
           f"成片 `{Path(r['film']).name}`，{t['film']['duration']:.1f} 秒（参考 {t['reference']['duration']:.1f} 秒，比例 {t['duration_ratio']}）；"
           f"程序自评 {r.get('program_quality_status')}。", '',
           '| 维度 | 分数 | 说明 |', '|---|---|---|',
           f"| 剧情 | {r['story']['score']} | 没看过参考的观众能否看出同一个故事：关系 {r['story']['match']['relationship']}、结尾 {r['story']['match']['ending']}、主旨 {r['story']['match']['theme']} |",
           f"| 画面 | {r['picture']['score']} | 逐句对照参考同一时刻：场所功能、谁对谁、动作情绪（{r['picture']['lines']} 句） |",
           f"| 台词 | {r['script']['score']} | 改编台词是否保留原句作用；听写字错率 {r['script'].get('mean_cer')} |",
           f"| 口型 | {r['lipsync']['score']} | 画内 {r['lipsync']['on_screen_lines']} 句通过 {r['lipsync']['passed']} 句；画外 {r['lipsync']['off_screen_lines']} 句不判 |",
           f"| 技术 | — | 1280×720={t['landscape_1280x720']}，黑屏 {t['black_s']} 秒，静止 {t['frozen_s']} 秒 |", '',
           '## 参考情节逐条', '', '| 参考 | 结果 | 依据 |', '|---|---|---|']
    beats = {b['id']: b for b in r['story']['reference_card']['beats']}
    for m in r['story']['match']['beats']:
        out.append(f"| {m['ref']} {beats[m['ref']]['content'][:30]} | {m['status']} | {str(m.get('note', ''))[:60]} |")
    out += ['', '## 逐句', '', '| 句 | 台词 | 画面(场所/人/动作) | 口型 | 依据 |', '|---|---|---|---|---|']
    for l in r['lines']:
        c = l.get('check') or {}
        p = c.get('picture', {})
        lip = ('画外' if not l['on_screen'] else f"{c.get('speaker_visible')}/{c.get('mouth')}/他人{c.get('other_mouth')}") if c else '—'
        out.append(f"| {l['id']} | {l['text'][:24]} | {p.get('setting')}/{p.get('people')}/{p.get('action')} | {lip} | {str(p.get('evidence', ''))[:50]} |")
    return '\n'.join(out) + '\n'


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--home', required=True)
    ap.add_argument('--creative')
    ap.add_argument('--film-dir', help='folder holding dialogue_result.json')
    ap.add_argument('--manifest', help='film described by a manifest instead of a standard preview folder')
    ap.add_argument('--out', required=True)
    ap.add_argument('--asr-model')
    ap.add_argument('--paid', action='store_true', help='allow paid Qwen-Omni requests')
    a = ap.parse_args()
    r = evaluate(a.home, a.creative or '', a.film_dir or '', a.out, paid=a.paid, asr_model=a.asr_model, manifest=a.manifest)
    print(json.dumps({k: r[k]['score'] for k in ('story', 'picture', 'script', 'lipsync')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
