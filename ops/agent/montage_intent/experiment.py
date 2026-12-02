"""Equal-budget, single-model 2×2 edit sessions. All parameters concern general edit operations."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import json
import os
from media_tools import inspect, FPS,TOTAL,SPEECH_START,read,save,sha,ff,checked,expand,subrows,render,proxy,pair
from model_request import Gateway
from action_io import run_lock
from request_budget import BudgetExceeded
from omni_story.agent.tool_contract import parse_call, call_receipts

from omni_story.app.application.agents.dialogue_editor import DECISIONS, VISUAL_READS, TOKEN_CAP
# Conservative shared reservation for the bounded catalog, two optional 1120px boards and reply.
RESERVE=18000
TARGETS={'show':'热心展示','doubt':'买方起疑'}
GROUPS={'G00':(False,False),'G10':(True,False),'G01':(False,True),'G11':(True,True)}

def fn(name,description,props):
    return {'type':'function','function':{'name':name,'description':description,'parameters':{'type':'object','properties':props,'required':list(props)}}}
integer={'type':'integer'}
string={'type':'string'}
source={'type':'string','enum':['K','R']}
cut={'type':'object','properties':{'source':source,'start':integer,'frames':integer},'required':['source','start','frames']}
edits={'type':'array','items':cut}
SUBMIT=fn('submit_edit','提交完整时间轴。每刀 source、源起帧 start、持续帧数 frames。各刀合计固定片长。保留或拆并均可。',{'cuts':edits,'purpose':string})
LOOK=fn('inspect_source','看片池内指定源区间，返回独立观察。start 含，end 不含。',{'source':source,'start':integer,'end':integer,'question':string})
TRY=fn('audition_patch','在当前版本的成片区间 [left,right) 试用备选剪法。cuts 总长须等于区间长度。看现版与备选的局部同声对照，当前版不变。',{'left':integer,'right':integer,'cuts':edits,'purpose':string})
ADOPT=fn('adopt_patch','把刚试看的备选应用到当前版本。',{'reason':string})
STOP=fn('finish','结束。保留当前版，记录是否已达到目标。',{'status':{'type':'string','enum':['complete','incomplete']},'reason':string})

def used(root,run):
    return sum(read(f)['response'].get('usage',{}).get('total_tokens',0) for f in (root/'ledger').glob(run+'-*/response*.json'))

def observation(response):
    choice=response['choices'][0]
    value=choice['message'].get('content') or ''
    if choice['finish_reason']=='length':return {'status':'truncated','observation':value[:420]}
    try:return {'status':'ok','observation':json.loads(value.strip().removeprefix('```json').removesuffix('```').strip())}
    except ValueError:return {'status':'unstructured','observation':value[:650]}

def execute(root,gateway,group,target,dialogue=None,*,replay=None):
    if dialogue is not None and dialogue.grounded and (group,target) == ('G11','after') and replay is None:
        from cue_edit_loop import execute_dialogue
        return execute_dialogue(root, gateway, group, target, dialogue)
    with run_lock(root/'runs'/(group+'-'+target)):
        return run_edit(root,gateway,group,target,dialogue,replay=replay)


def run_edit(root,gateway,group,target,dialogue=None,*,replay=None):
    evidence,local=GROUPS[group]
    run=group+'-'+target
    grounded=dialogue is not None and dialogue.grounded
    cast=[]
    directory=root/'runs'/run
    directory.mkdir(parents=True,exist_ok=True)
    prior=read(directory/'final.json') if (directory/'final.json').exists() else None
    if (root/'frozen.json').exists():
        if not prior:raise ValueError('Frozen run missing its final-state receipt')
        return prior
    recover=False
    if prior and grounded and prior['status'] in ('complete','token_budget') and prior['versions'] and not prior.get('review_checked') and not prior.get('section_recovery'):
        last=read(directory/f"v{prior['final_version']}"/'edit.json')
        recover=not dialogue.complete_review(last.get('readback'))
    if prior and not recover:return prior
    inputs=root/'input'
    sources=read(inputs/'sources.json')
    clock=read(inputs/'clock.json')
    if dialogue:
        from audio_clock import check_clock
        check_clock(inputs/'line.m4a',clock)
    if dialogue is None:
        title=TARGETS[target]
        total=TOTAL
        base={'意图':title,'配音':{'台词':clock['text'],'说话角色':clock['speaker'],'时段秒':[SPEECH_START/FPS,round(clock['sample_range'][1]/clock['rate'],3)]},
              '成片帧数':total,'fps':FPS,'素材帧数':{k:v['frames'] for k,v in sources.items()},'已有素材观察':read(inputs/'catalog.json')}
    else:
        title='按参考的问答形式完成固定对白'
        total=clock['total_frames']
        base={'意图':title,'固定对白':clock['lines'],'成片帧数':total,'fps':FPS,'素材帧数':{k:v['frames'] for k,v in sources.items()}}
    if evidence:base['附图']='全池等间隔采样图。每格标有真实源帧号，可选任意未采样帧。'
    boards=[inputs/(k+'.jpg') for k in sources] if evidence else []
    events=[]
    current=None
    versions=[]
    candidate=None
    watches=0
    decision_limit, watch_limit, token_limit = DECISIONS, VISUAL_READS, TOKEN_CAP
    if replay is not None:
        events, parent = replay.restore(directory)
        current = parent['cuts']
        versions = [parent]
        decision_limit = len(events) + replay.decision_limit
        watch_limit, token_limit = replay.watch_limit, replay.token_limit
    gateway.set_budget(run+'-',decision_limit+watch_limit+4,token_limit)
    status='budget_exhausted'
    section_recovery=bool(recover and prior['status']=='token_budget')
    def can_call(reserve=None):
        allowance=reserve if reserve is not None else RESERVE
        return used(root,run)+allowance<=token_limit
    def watch(key,request,film,extra=(),reply_limit=None,reserve=None):
        nonlocal watches
        if watches>=watch_limit or not can_call(reserve):return {'status':'budget','observation':'本次观察额度不足'}
        watches+=1
        try:
            response=gateway.call(run+'-'+key,'glm',request+' 简短 JSON，自由描述，不确定就写未知。',media=[film,*extra],limit=reply_limit or (1800 if dialogue else 900))
        except BudgetExceeded as err:
            return {'status':'budget','observation':str(err)}
        return {**observation(response),'media_sha':sha(film),'sent_frames':inspect_clip_frames(film)}
    latest_observation=versions[-1].get('readback') if versions else None
    def section_read(folder,n):
        records=[]
        issues=[]
        for ids,request,media in dialogue.review_sections(folder/'film.mp4',folder):
            # One <=10s, 640px clip in this task. Large inputs retain the conservative full-call reservation.
            frames=inspect_clip_frames(media)
            allowance=6000 if frames<=100 else RESERVE
            result=watch(f'section{n}-{ids[0]}',request,media,reply_limit=2100,reserve=allowance)
            save(folder/f'section-{ids[0]}-review.json',result)
            obj=result.get('observation')
            speakers=obj.get('speakers') if isinstance(obj,dict) else None
            if result.get('status')=='ok' and isinstance(speakers,list) and len(speakers)==len(ids):
                records.extend([[i,speaker,'未单评口型'] for i,speaker in zip(ids,speakers)])
                issues.append(obj.get('fix',''))
        return {'status':'ok' if len(records)==len(dialogue.lines) else 'partial','film_sha':sha(folder/'film.mp4'),
                'observation':{'lines':records,'fix':issues}}
    def dialogue_read(folder,rows,n,*,recovery=False):
        sheet,request=dialogue.review_packet(folder/'film.mp4',folder,rows,cast)
        obs=watch(('recheck' if recovery else 'read')+str(n),request,folder/'preview.mp4',[sheet],3000)
        if not dialogue.complete_review(obs) and not recovery and watches<watch_limit and can_call():
            save(folder/'partial-review.json',obs)
            obs=section_read(folder,n)
        return {**obs, 'film_sha':sha(folder/'film.mp4'), 'cue_ranges':[v['out'] for v in dialogue.lines]}
    def accept(rows,action,n,obs=None):
        nonlocal current,candidate,latest_observation
        version=len(versions)
        folder=directory/f'v{version}'
        film=folder/'film.mp4'
        render(root,rows,film,total=total)
        if obs is None:
            view=folder/'preview.mp4';proxy(film,view)
            if dialogue is not None:
                obs=dialogue_read(folder,rows,n)
            else:
                obs=watch(f'read{n}','第一次观看。谁在做什么，画面里的态度怎样发展？说清能看见的线索和秒数。若听得清，另写听到了什么。',view)
        obs={**obs,'film_sha':sha(film)}
        ver={'version':version,'action':action,'cuts':rows,'sha256':sha(film),'readback':obs}
        save(folder/'edit.json',ver)
        versions.append(ver);current=rows;candidate=None;latest_observation=obs
        return {'version':version,'cuts':rows,'readback':obs}
    if recover:
        save(directory/('pre-section-final.json' if section_recovery else 'pre-recovery-final.json'),prior)
        events=read(directory/'trace.json')
        versions=[read(directory/f'v{i}'/'edit.json') for i in range(prior['versions'])]
        current=versions[-1]['cuts']
        cast=next(e['args']['cast'] for e in reversed(events) if e.get('tool')=='submit_edit' and 'result' in e)
        watches=prior['watches']
        folder=directory/f"v{prior['final_version']}"
        latest_observation=(section_read(folder,len(events)) if section_recovery else dialogue_read(folder,current,len(events),recovery=True))
        save(folder/('section-review.json' if section_recovery else 'recovered-review.json'),latest_observation)
        events[-1]['technical_recovery']={'problem':'逐句复看回执不完整，从相同成片恢复。原调用及工具费用保留。','readback':latest_observation}
        save(directory/'trace.json',events)
    for n in range(len(events),decision_limit):
        # Actual prior decision payloads bound repeated same-session recovery requests.
        reserve=None
        if section_recovery:
            samples=[read(f)['response']['usage']['prompt_tokens'] for f in (root/'ledger').glob(run+'-decision*/response.json')]
            reserve=max(samples)+4500
        if not can_call(reserve):status='token_budget';break
        tools=[dialogue.submit_schema(SUBMIT) if grounded else SUBMIT,STOP]
        if watches<watch_limit:tools.append(LOOK)
        if current and local and watches<watch_limit:tools.append(TRY)
        if candidate:tools.append(ADOPT)
        state={**base,'时间轴':current or [],'刚试看的备选':candidate and {k:candidate[k] for k in ('left','right','cuts','readback')},
               '历史':[{k:v for k,v in e.items() if k!='tool_exchange'} for e in events],'剩余决策':decision_limit-n,'剩余看片':watch_limit-watches}
        if replay is not None:
            replay.prepare_turn(state,tools,len(versions)-1)
        if dialogue:
            tools=dialogue.bind_sources(tools,sources)
            state['创作约定']=dialogue.brief
        if grounded:state['本版角色依据']=cast
        message='你是唯一剪辑师。用固定素材和音轨创作一条短片，自行决定画面和剪法。每轮请选择一个工具。所有帧从0起算。只写简短工作意图。'+json.dumps(state,ensure_ascii=False,separators=(',',':'))
        previous=events[-1].get('tool_exchange',[]) if events else []
        try:
            response=gateway.call(run+f'-decision{n}','glm',message,media=boards,tools=tools,limit=2000,history=previous)
        except BudgetExceeded:
            status='token_budget';break
        calls=response['choices'][0]['message'].get('tool_calls') or []
        event={'turn':n+1,'proposals':len(calls)}
        try:
            name,a=parse_call(response['choices'][0],tools)
            event.update(tool=name,args=a,call_id=calls[0]['id'])
            if name not in [t['function']['name'] for t in tools]:raise ValueError('工具在当前状态不可用')
            if name=='submit_edit':
                rows=checked(a['cuts'],total,sources)
                new_cast=dialogue.validate_cast(a.get('cast'),sources) if grounded else []
                if current and expand(current)==expand(rows):raise ValueError('画面未变，当前版本号未变')
                cast=new_cast
                event['result']=accept(rows,name,n)
            elif replay is not None and name=='watch_current':
                view, question, receipt = replay.window(directory,versions,a,n,total)
                event['result']={**receipt,**watch(f'current{n}',question,view)}
            elif name=='inspect_source':
                k,lo,hi=a['source'],a['start'],a['end']
                if k not in sources or type(lo)!=int or type(hi)!=int or not 0<=lo<hi<=sources[k]['frames']:raise ValueError('源区间无效')
                film=directory/f'look{n}.mp4'
                ff('-i',sources[k]['path'],'-vf',f'trim=start_frame={lo}:end_frame={hi},setpts=PTS-STARTPTS,fps=8,scale=640:360','-an','-threads',2,film)
                event['result']=watch(f'look{n}',('先独立观察外观、站位和物品归属，再检验下述提问中的身份假设。可明确反驳或写不确定。' if grounded else '')+'独立观看这段连续素材，按片内相对秒回复。'+a['question'],film)
            elif name=='audition_patch':
                lo,hi=a['left'],a['right']
                if type(lo)!=int or type(hi)!=int or not 0<=lo<hi<=total:raise ValueError('成片区间无效')
                portion=checked(a['cuts'],hi-lo,sources)
                rows=subrows(current,0,lo)+portion+subrows(current,hi,total)
                if expand(rows)==expand(current):raise ValueError('备选与当前版所有帧均相同')
                folder=directory/f'try{n}'
                render(root,rows,folder/'film.mp4',total=total)
                pair(directory/f'v{len(versions)-1}'/'film.mp4',folder/'film.mp4',folder/'full_pair.mp4',low=True)
                start=max(0,lo-15);end=min(total,hi+15)
                view=folder/'pair.mp4'
                ff('-i',folder/'full_pair.mp4','-ss',str(start/FPS),'-t',str((end-start)/FPS),'-c:v','libx264','-threads',2,'-c:a','aac',view)
                obs=watch(f'try{n}',('检查新旧剪法能否认出谁在说，换人时画面是否跟上；口部遮挡按归属判断。' if grounded else '')+'同时观察左右两条短片。各自像在发生什么？两边如有不同请说明可见依据。听不清的声音写未知。',view)
                candidate={'left':lo,'right':hi,'cuts':portion,'rows':rows,'readback':obs,'folder':str(folder)}
                save(folder/'proposal.json',candidate)
                event['result']={'current':'左','candidate':'右','output_window':[start,end],'readback':obs}
            elif name=='adopt_patch':
                event['result']=accept(candidate['rows'],name,n)
            elif name=='finish':
                if a['status'] not in ['complete','incomplete'] or (a['status']=='complete' and not current):raise ValueError('交付状态与版本不符')
                valid_read=(latest_observation or {}).get('status')=='ok' and (latest_observation or {}).get('film_sha')==versions[-1]['sha256'] if versions else False
                if a['status']=='complete' and (not valid_read or (dialogue and not dialogue.complete_review(latest_observation))):
                    raise ValueError('逐句复看没有返回完整记录，无法将此版标作已完成。可重新提交改动或如实以 incomplete 停止。')
                status=a['status'];event['result']={'kept_version':len(versions)-1}
        except (ValueError,KeyError,TypeError) as err:event['error']=str(err)
        event['tool_exchange']=call_receipts(response['choices'][0]['message'],event.get('result',{'executed':False,'error':event.get('error')}))
        events.append(event);save(directory/'trace.json',events)
        if name_if(event)=='finish' and 'result' in event:break
    record={'run':run,'group':group,'target':title,'source_evidence':evidence,'local_trial':local,'status':status,
            'versions':len(versions),'final_version':len(versions)-1,'watches':watches,'tokens':used(root,run)}
    if dialogue:record.update(review_checked=dialogue.complete_review(latest_observation),section_recovery=section_recovery)
    assert record['tokens']<=token_limit
    save(directory/'final.json',record)
    print(run,record['status'],record['versions'],record['tokens'],flush=True)
    return record

def inspect_clip_frames(path):
    return int(next(s for s in inspect(path) if s['codec_type']=='video')['nb_frames'])

def name_if(event):return event.get('tool')

if __name__=='__main__':
    import sys
    root=Path(sys.argv[1]);gateway=Gateway(root)
    # Interleaved conditions avoid a single feature always running first.
    jobs=[('G00','show'),('G11','doubt'),('G10','show'),('G01','doubt'),('G11','show'),('G00','doubt'),('G01','show'),('G10','doubt')]
    with ThreadPoolExecutor(3) as ex:
        tasks=[ex.submit(execute,root,gateway,g,t) for g,t in jobs]
        for future in as_completed(tasks):future.result()

