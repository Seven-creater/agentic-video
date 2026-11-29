"""Choose and repair cuts on a frozen recording. Resume v1 runs with their original contract."""
import argparse
import json
from pathlib import Path
from urllib.error import HTTPError

import cut_draft
import frozen_menu_v1 as legacy
from cut_draft import CutDraft
from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.agent.session import digest
from omni_story.library.state import write_json
from omni_story.library.question_first import http_post

GUIDE = legacy.GUIDE + (' 镜号是绑定真实素材的稳定窗口ID。offset取窗口内合法整数帧，区间含两端。'
    '首次submit按刀号顺序交全批。工具退回时已留住可行刀，只补错误刀；也可同时修改前面已留的刀。')


def context_for(data, slots, prefix, group, draft):
    compact, _, memory, skill = legacy.CONFIGS[group]
    ids = {i for s in slots for i in s['speaks']}
    pool = data['pool']
    context = dict(goal=data['goal'], cast=data['cast'],
        catalog={k:[v['frames'],v.get('action',''),v.get('speech',''),v.get('people',[])] for k,v in pool.items()},
        cues=[[c['id'],c['role'],c['text'],c['a'],c['voiced'][0] if c['voiced'] else None,
               c['voiced'][-1] if c['voiced'] else None] for c in data['cues']
              if not compact or any(abs(c['id']-i)<=1 for i in ids)],
        slots=slots, previous=prefix[-2:] if compact else prefix, used_once=legacy.occupied(data,prefix),
        offsets_by_length=draft.menu())
    if not compact:
        context['observations'] = list(dict.fromkeys(observation(v) for v in pool.values()))
    if data.get('relation_context'):
        context['reference_relations'] = data['relation_context']
    if memory:
        context['prior_cases'] = data['case']
        context['matched_source_facts'] = {k:[[r['actor'], round((r['start']-v['start'])*30),
            round((r['end']-v['start'])*30),r['text']] for r in data['facts']
            if r['source_sha']==v['source_sha'] and r['start']<v['end'] and r['end']>v['start']] for k,v in pool.items()}
    if skill:
        context['procedure'] = data['skill']
    return context


def observation(source):
    return source.get('observation') or ' '.join([source.get('action',''),source.get('speech','')])


def call_model(client, folder, key, messages):
    payload = dict(model=client.model,messages=messages,tools=legacy.tools_schema(False),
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


def run(data, folder, group, server, steps=7):
    folder.mkdir(parents=True,exist_ok=True)
    lock = folder/'signature.json'
    old_source = Path(legacy.__file__).read_text()
    if lock.exists() and read(lock)==digest([data,group,legacy.GUIDE,old_source]):
        return legacy.select(data,folder,group,server)
    version = digest([data,group,GUIDE,steps,Path(__file__).read_text(),Path(cut_draft.__file__).read_text(),old_source])
    if lock.exists() and read(lock)!=version:
        raise ValueError('Use a new directory for a changed input or policy')
    write_json(lock,version)
    slots = legacy.layout(data)
    prefix, events = [], []
    client = Decisions(folder,server)
    for start in range(0,len(slots),6):
        block = slots[start:start+6]
        ck = folder/f'block-{start}.json'
        if not ck.exists():
            draft = CutDraft(data,block,prefix)
            ctx = context_for(data,block,prefix,group,draft)
            write_json(folder/f'input-{start}.json',ctx)
            messages=[dict(role='user',content=GUIDE+'\n'+json.dumps(ctx,ensure_ascii=False,separators=(',',':')))]
            log=[dict(who='harness',tool='legal_ranges',status='ok')]
            for step in range(steps):
                reply=call_model(client,folder,f'call-{start:02}-{step:02}',messages)
                if not reply.get('choices'):
                    if str(reply.get('error',{}).get('code')) in ('429','1302','1305'):
                        import time
                        time.sleep(min(30,4*(step+1)))
                        continue
                    raise RuntimeError(str(reply.get('error')))
                msg=reply['choices'][0]['message']
                messages.append({k:v for k,v in msg.items() if k in ('role','content','tool_calls')})
                calls=msg.get('tool_calls',[])
                accepted=None
                generation=draft.version
                for call in calls:
                    name=call['function']['name']
                    status='ok'
                    try:
                        args=json.loads(call['function']['arguments'])
                        if name=='inspect':
                            result=observation(data['pool'][args['shot']])
                        elif name=='submit':
                            rows, result=draft.apply(args['rows'],generation)
                            if rows is None:status='rejected'
                            else:accepted=rows
                        else:raise ValueError('unknown tool')
                    except (TypeError,ValueError,KeyError) as exc:
                        status,result='rejected',{'error':str(exc)}
                    log.append(dict(who='model',tool=name,status=status,result=result))
                    messages.append(dict(role='tool',tool_call_id=call['id'],content=json.dumps({'status':status,'result':result},ensure_ascii=False)))
                if accepted is not None:
                    write_json(ck,dict(cuts=accepted,events=log))
                    break
                if not calls:
                    messages.append(dict(role='user',content='请调用 submit 或 inspect。'))
            else:
                write_json(folder/f'exhausted-{start}.json',log)
                raise RuntimeError(f'No executable cut in block {start}')
        completed=read(ck)
        prefix.extend(completed['cuts'])
        events.extend(completed['events'])
    write_json(folder/'edit.json',dict(cuts=prefix,events=events,mapping=align(data['cues'],prefix,data['pool'],data['frames']),signature=version))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case',type=Path);parser.add_argument('folder',type=Path)
    parser.add_argument('group',choices=legacy.CONFIGS);parser.add_argument('--server',type=Path,required=True)
    a=parser.parse_args()
    run(read(a.case),a.folder,a.group,a.server)
