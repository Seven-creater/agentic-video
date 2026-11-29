"""Paired editing trials on an existing cast, candidate pool, cut clock and audio."""
import argparse
import json
import math
import os
import random
import time
from pathlib import Path
from urllib.error import HTTPError

from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.agent.session import digest
from omni_story.library.question_first import http_post
from omni_story.library.state import write_json


CONFIGS = {
    'ct00': (False, False, False, False), 'ct10': (True, False, False, False),
    'ct01': (False, True, False, False), 'ct11': (True, True, False, False),
    'ms00': (True, True, False, False), 'ms10': (True, True, True, False),
    'ms01': (True, True, False, True), 'ms11': (True, True, True, True),
}
GUIDE = ('为已有固定配音选择真实源镜（30fps）。完全遵守锁定角色与说话顺序，'
         '让观众看清谁和谁对话，人物和地点连续。可切说者、听者、关系镜或物件，'
         '稳定回应可复用，避免显著动作倒带、无关角色和错误嘴动。'
         '可用 inspect 读取原镜的观察，或 submit 一次提交本组全部剪点。'
         '用现有镜号或窗口号。每次只返回一个函数调用。')

def layout(data):
    result = []
    a = 0
    for i, cut in enumerate(data['baseline']):
        b = a + cut['frames']
        lines = [c['id'] for c in data['cues'] if any(a <= v < b for v in c['voiced'])]
        result.append(dict(id=i + 1, a=a, b=b, length=b-a, speaks=lines))
        a = b
    assert a == data['frames']
    return result


def occupied(data, cuts):
    used = []
    for c in cuts:
        src = data['pool'][c['shot']]
        a = round(src['start']*30) + c['offset']
        for sha, lo, hi in data['protected']:
            beg, end = max(a,lo), min(a+c['frames'],hi)
            if sha == src['source_sha'] and beg < end:
                used.append((sha,beg,end))
    return used


def allowed(src, offset, n, used):
    a = round(src['start']*30) + offset
    return (0 <= offset <= src['frames'] - n and not any(
        sha == src['source_sha'] and a < hi and lo < a+n for sha,lo,hi in used))


def make_menu(data, slots, prefix):
    """Coarse alternative starts per feasible shot; retain its first use of a protected action."""
    used = occupied(data, prefix)
    menus = {}
    for slot in slots:
        rows = []
        for shot,src in data['pool'].items():
            n = slot['length']
            opts = [i for i in range(src['frames']-n+1) if allowed(src,i,n,used)]
            if opts:
                indices = sorted({0, len(opts)//4, len(opts)//2, 3*len(opts)//4, len(opts)-1})
                rows.extend((shot, opts[i]) for i in indices)
        menus[slot['id']] = rows
    return menus


def tools_schema(windowed):
    def fun(name, desc, properties, required):
        return dict(type='function',function=dict(name=name,description=desc,
            parameters=dict(type='object',properties=properties,required=required)))
    fields = {'slot':{'type':'integer'}, 'shot':{'type':'string'}, 'offset':{'type':'integer'}}
    desc = '每刀用 slot 刀号、shot 镜号、offset 源镜内从0算的整数帧。'
    if windowed: desc += '只从本刀提供的镜号和可用入帧列表中选择精确的一项。'
    row = {'type':'object','properties':fields,'required':list(fields)}
    return [fun('submit',desc,{'rows':{'type':'array','items':row}},['rows']),
            fun('inspect','读取单一镜号的完整已看片观察。',{'shot':{'type':'string'}},['shot'])]


def select(data, folder, group, server):
    folder.mkdir(parents=True,exist_ok=True)
    settings = CONFIGS[group]
    compact, windowed, memory, skill = settings
    signature=digest([data,group,GUIDE,Path(__file__).read_text()])
    lock=folder/'signature.json'
    if lock.exists() and read(lock)!=signature:
        raise ValueError('Changed experiment inputs require a fresh trial directory')
    write_json(lock,signature)
    client=Decisions(folder, server)
    slots=layout(data)
    prefix=[]
    events=[]
    pool=data['pool']
    catalog={k:[v['frames'],v.get('action',''),v.get('speech',''),v.get('people',[])] for k,v in pool.items()}
    refs={k:v.get('observation') or ' '.join([v.get('action',''),v.get('speech','')]) for k,v in pool.items()}
    cues=[[c['id'],c['role'],c['text'],c['a'],c['voiced'][0] if c['voiced'] else None,
           c['voiced'][-1] if c['voiced'] else None] for c in data['cues']]
    for start in range(0,len(slots),6):
        subset=slots[start:start+6]
        saved=folder/f'block-{start}.json'
        if saved.exists():
            prev=read(saved);prefix.extend(prev['cuts']);events.extend(prev['events']);continue
        block_events=[]
        menus=make_menu(data,subset,prefix) if windowed else {}
        if windowed:block_events.append({'tool':'legal_windows','who':'harness','status':'ok'})
        ids={i for s in subset for i in s['speaks']}
        context=dict(goal=data['goal'], cast=data['cast'], catalog=catalog,
                     cues=[r for r in cues if not compact or any(abs(r[0]-i)<=1 for i in ids)],
                     slots=subset, previous=prefix[-2:] if compact else prefix,
                     used_once=occupied(data,prefix))
        if not compact:context['observations']=list(dict.fromkeys(refs.values()))
        if not windowed:
            context['protected_local']={k:[[max(0,lo-round(v['start']*30)), min(v['frames'],hi-round(v['start']*30))]
                for sha,lo,hi in data['protected'] if sha==v['source_sha'] and lo<round(v['start']*30)+v['frames'] and hi>round(v['start']*30)] for k,v in pool.items()}
        else:
            offered={}
            for i,rows in menus.items():
                choices={}
                for shot,off in rows:
                    choices.setdefault(shot,[]).append(off)
                offered[i]=choices
            context['windows_by_slot']=offered
            context['menu_format']='本刀 -> 镜号 -> 可以选的源起始帧，offset 取列表中的一个整数。'
        if memory:
            context['prior_cases']=data['case']
            context['matched_source_facts']={k:[[r['actor'],round((r['start']-v['start'])*30),
                round((r['end']-v['start'])*30),r['text']] for r in data['facts']
                if r['source_sha']==v['source_sha'] and r['start']<v['end'] and r['end']>v['start']] for k,v in pool.items()}
        if skill:context['procedure']=data['skill']
        messages=[dict(role='user',content=GUIDE+'\n'+json.dumps(context,ensure_ascii=False,separators=(',',':')))]
        write_json(folder/f'input-{start}.json',context)
        for step in range(7):
            file=folder/f'call-{start:02}-{step:02}.json'
            stamp=file.with_suffix('.sent')
            if file.exists():reply=read(file)
            else:
                if stamp.exists():raise RuntimeError(f'Unconfirmed request {stamp}')
                write_json(stamp,{'request':digest(messages),'at':time.time()})
                try:
                    reply=http_post(client.url,{'Authorization':'Bearer '+client.key,'Content-Type':'application/json'},
                          dict(model=client.model,messages=messages,tools=tools_schema(windowed),tool_choice='auto',
                          temperature=0.2,max_tokens=1800,thinking={'type':'disabled'}))
                except HTTPError as exc:
                    reply={'error':{'code':exc.code,'message':str(exc)[:200]}}
                for choice in reply.get('choices',[]):choice.get('message',{}).pop('reasoning_content',None)
                write_json(file,reply)
            if not reply.get('choices'):
                if str(reply.get('error',{}).get('code')) in ('429','1302','1305'):
                    time.sleep(min(30,4*(step+1)));continue
                raise RuntimeError(str(reply.get('error'))[:300])
            msg=reply['choices'][0]['message'];calls=msg.get('tool_calls',[])
            messages.append({k:v for k,v in msg.items() if k in ('role','content','tool_calls')})
            if not calls:
                messages.append({'role':'user','content':'请直接调用 submit 或 inspect，使用给出的 schema。'})
                continue
            accepted=None
            for call in calls:
                name=call['function']['name']
                try:
                    args=json.loads(call['function']['arguments'])
                    if name=='inspect': response=refs[args['shot']]
                    elif name=='submit':
                        new=[]
                        rows=args['rows']
                        if [r['slot'] for r in rows]!=[s['id'] for s in subset]:raise ValueError('按顺序给本组每刀一个结果')
                        for s,row in zip(subset,rows):
                            pair=(row['shot'],row['offset'])
                            if windowed and pair not in menus[s['id']]:
                                raise ValueError(f"第{s['id']}刀所选镜号和入点不在本刀提供的列表内")
                            options=[pair]
                            used=occupied(data,prefix+new)
                            pick=next(((k,o) for k,o in options if k in pool and type(o)==int and allowed(pool[k],o,s['length'],used)),None)
                            if not pick: raise ValueError(f"第{s['id']}刀无合法取段，长度{s['length']}帧，可能已重演一次性动作或落在源片外")
                            new.append(dict(shot=pick[0],offset=pick[1],frames=s['length']))
                        accepted=new;response='已锁定本组'
                    else:raise ValueError('未知工具')
                    status='ok'
                except (ValueError,TypeError,KeyError,IndexError) as exc:
                    status='rejected';response=str(exc)
                block_events.append(dict(tool=name,who='model',status=status))
                messages.append(dict(role='tool',tool_call_id=call['id'],content=json.dumps({'status':status,'result':response},ensure_ascii=False)))
            if accepted is not None:
                write_json(saved,dict(cuts=accepted,events=block_events))
                prefix.extend(accepted);events.extend(block_events);break
        else:raise RuntimeError(f'No executable cut in block {start}')
    mapping=align(data['cues'],prefix,pool,data['frames'])
    write_json(folder/'edit.json',dict(cuts=prefix,events=events,mapping=mapping,signature=signature))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('case',type=Path);p.add_argument('folder',type=Path);p.add_argument('group',choices=CONFIGS)
    p.add_argument('--server',type=Path,required=True);a=p.parse_args()
    select(read(a.case),a.folder,a.group,a.server)
