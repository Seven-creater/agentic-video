"""Compare reference briefs for editing with an optional model-directed local reread."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path

from media_tools import ff, read, save, sha
from model_request import Gateway

COMMON = (
    "你是改编剪辑师。根据参考片和未经核实的带时码转写，为后面从有限素材中选画面、"
    "按原来的对白或叙述剪辑留记录。保存主要内容、前后在和谁说话、关键问答原话及归属。"
    "地点、道具和表情可以换。画面切到的脸不一定是声音的来源，字幕也可能跨切。"
    "看不清写未知。不要预选动画素材。"
)
CHECK = (
    '两个格式都附 checks 数组。若某个说者、人物交接或叙事段存疑且影响后续剪辑，'
    '自行挑最值得回看的0到2处，每处 {"a":起秒,"b":止秒,"why":"要核实什么"}，'
    '每段最多8秒。证据够可留空。全片时码从0开始。只输出简洁合法 JSON。'
)
BASE = '输出 story（一句话）、beats（按顺序写关系和依据）、voice（按时间记录主要问答，注明说者和对象）。格式有弹性。'
STRUCT = (
    "输出 cast、scenes、turns 三个数组。cast 每项含 id、look（可见外观/声线）、narrative_role、casting_evidence。"
    "narrative_role 是改编中应贯穿的剧情角色：填自己或已列的一个角色ID，确实无法判断填?。"
    "分别判断真人外观是否可证、故事上谁承接谁。换装、遮脸或替身B-roll仍可能承接之前主角的行动；"
    "若前段准备、后段实施，说明可观察的动作衔接，再决定是否共用叙事ID。确实换搭档的两个人要分开。勿以认不出脸直接断定换了剧情人物。"
    "scenes 每项含 id、a、b、mode（dialogue/narration/visual/mixed/unknown）、kind（main/insert/other）、people（角色id数组）、"
    "goal（观众要看懂的关系、事件或变化，用一句话，不写镜头清单）、evidence（参考片具体怎么演，仅作原片依据）、flex（原声能承担什么，哪些动作、表情、道具可用其他画面代演）。若某个物件本身决定观众能否理解交易或行为，再把它的功能写入goal。"
    "按原参考逐场注明 mode 为 dialogue、narration、visual 或 mixed；画面没有发言时 turns 可为空，没有人物时 cast 可为空。同地、同一组人物的连续对话请归同一叙事场，逐句归属写进turns；正反打本身不是换场。场次与角色id及引用请统一用非空字符串。主要对话对象变化应能读出，插镜单列，场次数自定。turns 每项含 a、b、scene（场次id）、"
    "text、mode（dialogue或narration或unknown；字幕本身不能确定画内说者）、speaker、listener（角色id或?）、evidence（归属依据或为何未知）。按主要发言顺序写，"
    "长片可合并同一人的连续话，保住关键问答和转折。秒数用数字。不要求每句拍说者。"
)
TOKEN_LIMIT = 4600


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def check_interval(item, duration):
    a, b = item['a'], item['b']
    if not all(type(x) in (int, float) and math.isfinite(x) for x in (a, b)):
        raise ValueError('a,b 须为秒数')
    if not 0 <= a < b <= duration + .001:
        raise ValueError(f'无效秒区间 {a},{b}，片长 {duration}')


def normalize_record(obj, mode, duration):
    # The 4 fps proxy's last image may extend one sampling interval past the audio.
    edits = []
    if mode == 'structured':
        for i,person in enumerate(obj["cast"]):
            value = person.get("narrative_role")
            if value in ("自己","自身","self") and value not in {p["id"] for p in obj["cast"]}:
                person["narrative_role"] = person["id"]
                edits.append({"field":f"cast[{i}].narrative_role","from":value,"to":person["id"]})
        # Numeric IDs sometimes arrive as a number in turns and a string in scenes.
        # Canonicalize types only. Missing references and ID collisions still fail validation.
        for field, keys in (('cast', ('id',)), ('scenes', ('id',)), ('turns', ('scene','speaker','listener'))):
            for i, row in enumerate(obj[field]):
                for key in keys:
                    if type(row.get(key)) is int:
                        row[key] = str(row[key])
                        edits.append([field,i,key,'numeric-id'])
        for item in obj['scenes']:
            if isinstance(item.get('people'), list):
                item['people'] = [str(p) if type(p) is int else p for p in item['people']]
            flexible = item.get('flex')
            if isinstance(flexible, list) and all(isinstance(x,str) for x in flexible):
                item['flex'] = '、'.join(flexible)
                edits.append([item.get('id'),'flex-list'])
            if item.get('flex') == '':
                item['flex'] = '未知'
                edits.append([item.get('id'),'flex-unspecified'])
    fields = ['checks'] if mode == 'summary' else ['checks','scenes','turns']
    for field in fields:
        for i,item in enumerate(obj[field]):
            end = item.get('b')
            if type(end) in (int,float) and duration < end <= duration + .25:
                item['b'] = duration
                edits.append([field,i,'end',end,duration])
    return edits


class MissingObservation(ValueError):
    pass


def validate(obj, mode, duration, *, require_modes=False):
    checks = obj['checks']
    if not isinstance(checks, list) or len(checks) > 2:
        raise ValueError('checks 应为0到2项')
    for c in checks:
        check_interval(c, duration)
        if c['b']-c['a'] > 8.001 or not str(c['why']).strip():
            raise ValueError('待查区间最多8秒，需给出疑点')
    if mode == 'summary':
        if any(not obj.get(k) for k in ('story','beats','voice')):
            raise ValueError('摘要、关系和对白记录不能为空')
        return
    for key in ('cast','scenes','turns'):
        if not isinstance(obj[key],list) or (key == 'scenes' and not obj[key]):
            raise ValueError(key+' 需要非空数组')
    def identifiers(rows):
        ids = {v['id'] for v in rows if isinstance(v.get('id'),str) and v['id'].strip() and v['id'] != '?'}
        if len(ids) != len(rows):
            raise ValueError('id 无效或重复')
        return ids
    people = identifiers(obj['cast'])
    scenes = identifiers(obj['scenes'])
    for actor in obj['cast']:
        if not isinstance(actor.get('look'),str) or not actor['look'].strip():
            raise ValueError('缺稳定外观/声线说明')
    for s in obj['scenes']:
        check_interval(s, duration)
        if s.get("mode", "unknown") not in ("unknown","dialogue","mixed","visual","narration"):
            raise ValueError("场景 mode 无效")
        if s['kind'] not in ('main','insert','other') or not isinstance(s['people'],list) or set(s['people'])-people-{'?'}:
            raise ValueError('场次类别或角色引用错误')
        if any(not isinstance(s.get(k),str) or not s[k].strip() for k in ('goal','evidence','flex')):
            raise ValueError('逐场需要目标、证据和可替代项')
    if require_modes:
        missing = [s["id"] for s in obj["scenes"] if "mode" not in s]
        invalid = [i for i,t in enumerate(obj["turns"]) if t.get("mode") not in ("dialogue","narration","unknown")]
        if missing or invalid:
            raise MissingObservation(f"缺逐场或逐句表达形式。场次 {missing}，发言序号 {invalid}。对照原片补 mode；看不出可填 unknown。")
    seen_turns=set()
    for i, t in enumerate(obj["turns"]):
        try:
            check_interval(t, duration)
        except (KeyError, ValueError) as error:
            raise ValueError(
                f"turns[{i}].a/b 实收 {t.get('a')!r}, {t.get('b')!r}。应填 ASR 或源画面支持的绝对起止秒数；人物编号写 speaker/listener。{error}"
            ) from error
        if t['scene'] not in scenes or any(t[k] not in people|{'?'} for k in ('speaker','listener')):
            raise ValueError(f'发言引用无效：scene={t.get("scene")!r}, speaker={t.get("speaker")!r}, listener={t.get("listener")!r}；允许场次 {sorted(scenes)}，角色 {sorted(people)} 或 ?')
        if any(not isinstance(t.get(k),str) or not t[k].strip() for k in ('text','evidence')):
            raise ValueError('对白缺少内容或归属证据')
        identity=(t['scene'],t['a'],t['b'],t['text'].strip())
        if identity in seen_turns:raise ValueError(f'对白重复或相互冲突 {identity}。合说或不明可在一行 evidence 中列出。')
        seen_turns.add(identity)


def check_narrative_cast(obj):
    from collections import Counter

    cast = {v["id"]: v for v in obj["cast"]}
    if (len(cast) < 2 or len(obj["scenes"]) < 2) and not any(
        "narrative_role" in r for r in cast.values()
    ):
        return
    for role in cast.values():
        target = role.get("narrative_role")
        if target not in set(cast) | {"?"} or not role.get("casting_evidence"):
            raise MissingObservation(
                "跨场选角须逐角色填写 narrative_role 和 casting_evidence，分开真人认脸与剧情承接；不明可填 ?"
            )
        if target != "?" and cast[target].get("narrative_role") != target:
            raise ValueError("narrative_role 引用须直接指向代表角色，避免循环或多跳")
    for scene in obj["scenes"]:
        roles = [cast[k]["narrative_role"] for k in set(scene["people"]) if k in cast]
        shared = {k for k, n in Counter(roles).items() if k != "?" and n > 1}
        for target in shared:
            identities = {
                k for k in scene["people"] if k in cast and cast[k]["narrative_role"] == target
            }
            appearances = scene.get("appearance_spans", [])
            if not isinstance(appearances, list) or not all(isinstance(s, dict) for s in appearances):
                raise ValueError(f"场次 {scene['id']} 的 appearance_spans 需要带时码和外观证据的对象数组")
            spans = [span for span in appearances if span.get("id") in identities]
            if (
                {span["id"] for span in spans} == identities
                and all(
                    type(span.get("a")) in (int, float)
                    and type(span.get("b")) in (int, float)
                    and scene["a"] <= span["a"] < span["b"] <= scene["b"]
                    and isinstance(span.get("visible"), str)
                    and span["visible"].strip()
                    for span in spans
                )
                and not any(
                    one["id"] != two["id"]
                    and max(one["a"], two["a"]) < min(one["b"], two["b"])
                    for one in spans
                    for two in spans
                )
            ):
                continue
            raise ValueError(
                f"场次 {scene['id']} 的不同在场人物合并成同一角色，请复核人物交接。若是交替出现的同人造型，在场段补 appearance_spans 数组，每项 id,a,b,visible，给出不同造型互不重叠的原秒与实帧依据。"
            )
    for turn in obj.get("turns", []):
        a, b = turn["speaker"], turn["listener"]
        if (
            a != b
            and a in cast
            and b in cast
            and cast[a]["narrative_role"] not in ("?", None)
            and cast[a]["narrative_role"] == cast[b]["narrative_role"]
        ):
            raise ValueError("对话的发言人与另一听者不可在改编投成同一角色")


def query(gateway, key, prompt, media, mode, duration):
    error = ''
    need_media = True
    for attempt in range(2):
        tag = key + ('-format' if attempt else '')
        ans = gateway.call(tag, 'glm', prompt+error, media if need_media else [], limit=TOKEN_LIMIT)
        choice = ans['choices'][0]
        try:
            from omni_story.agent.tool_contract import parse_record
            obj = parse_record(choice)
            transforms = normalize_record(obj, mode, duration)
            validate(obj, mode, duration, require_modes=True)
            if mode != "summary":
                check_narrative_cast(obj)
            return {'record':obj,'accepted':True,'format_retry':attempt,'normalizations':transforms}
        except (KeyError,ValueError,AttributeError,TypeError) as exc:
            need_media = isinstance(exc, MissingObservation) or choice.get('finish_reason') == 'length' or not choice['message'].get('content') or 'appearance_spans' in str(exc)
            save(gateway.root / 'ledger' / tag / 'rejected.json', {'error':str(exc),'finish_reason':choice.get('finish_reason')})
            error = ' 上次未执行。只修复格式或无效引用，其他有依据的观察保留。草稿 '+str(choice['message'].get('content') or '')+' 校验 '+str(exc)+'。修正所报项。'
    return {'record':None,'accepted':False,'error':error}


def run(root, key, folder):
    source = folder/'reference.mp4'
    cfg = read(folder/'input.json')
    duration = cfg['duration']
    if sha(source) != cfg['proxy_sha']:
        raise ValueError('视频代理指纹改变')
    gw = Gateway(root)
    gw.set_budget(key+'-',12,250000)
    inputs = compact({'duration':duration,'asr':cfg['asr']})
    def design(mode):
        style = BASE if mode=='summary' else STRUCT
        p = COMMON + style + CHECK + inputs
        first = query(gw,key+'-'+mode+'-first',p,[source],mode,duration)
        save(folder/(mode+'-first.json'),first)
        if not first['accepted']:
            return
        checks = first['record']['checks']
        clips = []
        if mode=='structured':
            for i,c in enumerate(checks):
                dest = folder/f'local-{i}.mp4'
                ff('-i',source,'-ss',str(c['a']),'-t',str(round(c['b']-c['a'],5)),
                   '-map','0:v:0','-map','0:a:0','-c:v','libx264','-threads',2,'-preset','veryfast','-c:a','aac',dest)
                clips.append(dest)
        review = (COMMON+style+CHECK+'这是第二次核对。下面是你的原记录和原转写；如有局部附件，顺序与原记录的 checks 一致，仍用全片时码。'
                  '仅在有依据时更正，保留未决项；完整返回最终记录。'+inputs+compact(first['record']))
        def revision(tag, media):
            result = query(gw,key+'-'+tag,review,media,mode,duration)
            if not result['accepted']:
                result['fallback_to_first']=True
                result['record']=first['record']
            save(folder/(tag+'.json'),result)
        if clips:
            with ThreadPoolExecutor(2) as pool:
                futures=[pool.submit(revision,'structured-text',[]),pool.submit(revision,'structured-local',clips)]
                for f in futures: f.result()
        else:
            revision(mode+'-text',[])
            if mode=='structured':
                result=read(folder/'structured-text.json')
                save(folder/'structured-local.json',{**result,'reuse':'no_local_interval_requested'})
    with ThreadPoolExecutor(2) as pool:
        futures=[pool.submit(design,m) for m in ('summary','structured')]
        for f in futures: f.result()


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root',type=Path);cli.add_argument('key');cli.add_argument('input_folder',type=Path)
    args=cli.parse_args()
    run(args.root,args.key,args.input_folder)
