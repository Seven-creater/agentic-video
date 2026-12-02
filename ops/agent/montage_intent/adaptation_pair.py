"""One GLM, two isolated production ledgers, fixed raw footage, two independently written dubs."""
import hashlib
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import time
import wave

import numpy as np
from action_io import compact, fn, native_action, run_lock
from media_tools import ff, inspect, read, save, sha
from model_request import Gateway

FPS = 30
SAMPLE_RATE = 24000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
VOICES = {'M':'zh-CN-YunxiNeural', 'F':'zh-CN-XiaoxiaoNeural'}
CALLS, TOKENS, REVISIONS = 22, 250000, 2
S = {'type':'string','minLength':1}
def integer(lo,hi):
    return {'type':'integer','minimum':lo,'maximum':hi}
def objects(props,maximum):
    return {'type':'array','minItems':1,'maxItems':maximum,'items':{'type':'object','properties':props,'required':list(props),'additionalProperties':False}}
DUB = fn('write_dialogue','按画面重写成一场完整、可配音的对话，提交全文并合成两条声线。引导帧和每句之后的停顿由你决定。',
         {'lead':integer(0,24),'lines':objects({'actor':{'type':'string','enum':['P1','P2']},'text':S,'after':integer(0,50)},12)})
CUTS = fn('cut_picture','从指定源帧原速取景。每刀 at 为成片上的绝对起始帧；本刀持续到下一刀或全片结束。渲染并生成真实带声试剪。',
          {'cuts':objects({'at':integer(0,2400),'src':integer(0,488)},40)})
STOP = fn('freeze','交付眼前的这个真实渲染版本，并简记可见证据和仍有的疑点。',{'observation':S})
BRIEF = """你是唯一负责编剧、选演出和剪辑的制作人。用给定动画重新演绎参考，输出自然普通话双人对白；熟悉参考的观众应能认出模仿对象。对白可以重新设计，依据角色在画面里的开口、动作、停顿写出自己的话。看清谁在说、谁接话，开头到收尾要完整；避免照抄，避免旁白替代对话。源片原台词没有继承义务。对白近景可以复用，明显的单次动作不要重播。保持原速与完整画幅。源片从第0帧开始，30fps，共489帧。说者优先出镜，必要时听者反应可以承接话音。共同场景资料是创作参考，不要求重现服饰或真实地点。演员声线固定。图片的 frame 编号是源时间，不是成片时间。"""

def speak(folder, voice, text):
    key=hashlib.sha256((voice+'\0'+text).encode()).hexdigest()
    prefix=folder/key
    wav=prefix.with_suffix('.wav')
    if wav.exists():
        return wav
    folder.mkdir(exist_ok=True)
    mp3=prefix.with_suffix('.mp3')
    if not mp3.exists():
        tmp=prefix.with_suffix('.part.mp3')
        subprocess.run(['uv','tool','run','--from','edge-tts==7.4.2','edge-tts','--voice',voice,'--text',text,'--write-media',str(tmp)],check=True,timeout=65,stdout=subprocess.DEVNULL)
        assert tmp.stat().st_size>500
        tmp.replace(mp3)
    pcm=subprocess.check_output(['ffmpeg','-v','error','-i',str(mp3),'-ar',str(SAMPLE_RATE),'-ac','1','-f','s16le','-'])
    y=np.frombuffer(pcm,dtype='<i2')
    blocks=np.array_split(y,max(1,len(y)//240))
    active=np.array([np.abs(b.astype(float)).max()>130 for b in blocks])
    nz=np.flatnonzero(active)
    if not len(nz):
        raise ValueError('配音文件无有效声音')
    edges=np.cumsum([0]+[len(b) for b in blocks])
    first=max(0,edges[nz[0]]-720); last=min(len(y),edges[nz[-1]+1]+1200)
    tmp=prefix.with_suffix('.part.wav')
    write_wav(tmp,y[first:last]);tmp.replace(wav)
    return wav

def write_wav(path,y):
    with wave.open(str(path),'wb') as out:
        out.setparams((1,2,SAMPLE_RATE,0,'NONE',''));out.writeframes(y.astype('<i2').tobytes())

def assemble_audio(folder,stage,dub,voices):
    args=[(folder/'speech',voices[l['actor']],l['text']) for l in dub['lines']]
    # One TTS per exact voice/text. Different versions can reuse local audio without resending.
    with ThreadPoolExecutor(2) as pool:
        audio={key:f.result() for key,f in {key:pool.submit(speak,*key) for key in dict.fromkeys(args)}.items()}
    clock=[];chunks=[np.zeros(dub['lead']*SAMPLES_PER_FRAME,dtype='<i2')];frame=dub['lead']
    for line,key in zip(dub['lines'],args):
        with wave.open(str(audio[key]),'rb') as inp:
            y=np.frombuffer(inp.readframes(inp.getnframes()),'<i2')
        frames=math.ceil(len(y)/SAMPLES_PER_FRAME)
        clock.append({**line,'at':frame,'end':frame+frames,'voice':key[1],'audio_sha256':sha(audio[key])})
        rest=(frames+line['after'])*SAMPLES_PER_FRAME-len(y)
        chunks.extend((y,np.zeros(rest,dtype='<i2')))
        frame+=frames+line['after']
    write_wav(stage/'dub.wav',np.concatenate(chunks))
    rec={'fps':FPS,'total':frame,'lines':clock};save(stage/'clock.json',rec)
    return rec

def check_dub(dub):
    if len({l['actor'] for l in dub['lines']})!=2:
        raise ValueError('该任务为双人对白，两人均需有自己说出的话。')
    if any(not l['text'].strip() or len(l['text'])>85 for l in dub['lines']):
        raise ValueError('请给每句填入1至85字的可朗读台词。角色、舞台说明放在台词外。')

def check_cut(cuts,total,count):
    ats=[c['at'] for c in cuts]
    if ats[0]!=0 or sorted(set(ats))!=ats or ats[-1]>=total:
        raise ValueError(f'成片长{total}帧。at 必须从0开始，严格递增，最后一项小于{total}。')
    for i,(c,end) in enumerate(zip(cuts,ats[1:]+[total]),1):
        length=end-c['at']
        if c['src']+length>count:
            raise ValueError(f'第{i}刀成片[{c["at"]},{end})需{length}帧，源入点{c["src"]}余{count-c["src"]}帧。保持刀长可用入点0..{count-length}，或拆出下一刀。')

def render(stage,source,cuts,total):
    ends=[c['at'] for c in cuts[1:]]+[total]
    filters=[];execution=[]
    for i,(c,end) in enumerate(zip(cuts,ends)):
        length=end-c['at'];a=c['src'];b=a+length
        filters.append(f'[0:v]trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS[v{i}]')
        execution.append({'out':[c['at'],end],'src':[a,b]})
    filters.append(''.join(f'[v{i}]' for i in range(len(cuts)))+f'concat=n={len(cuts)}:v=1:a=0[out]')
    ff('-i',source,'-i',stage/'dub.wav','-filter_complex',';'.join(filters),'-map','[out]','-map','1:a:0','-map_metadata','-1','-c:v','libx264','-crf','17','-preset','veryfast','-pix_fmt','yuv420p','-c:a','aac','-b:a','128k','-movflags','+faststart',stage/'cut.mp4')
    st=inspect(stage/'cut.mp4')
    assert int(st[0]['nb_frames'])==total and abs(float(st[1]['duration'])-total/FPS)<0.042
    save(stage/'executed-cuts.json',execution)
    ff('-i',stage/'cut.mp4','-vf','fps=12,scale=640:-2','-c:v','libx264','-crf','22','-preset','veryfast','-c:a','aac','-b:a','96k','-map_metadata','-1',stage/'review.mp4')
    return execution

def run(root,transfer):
    common=root/'共享';out=root/('run-on' if transfer else 'run-off')
    with run_lock(out):
        if (out/'freeze.json').exists(): return
        g=Gateway(out);g.set_budget('edit',CALLS,TOKENS)
        source=common/'字幕处理/pool/stone.mp4'
        count=int(inspect(source)[0]['nb_frames']); assert count==489
        structure=read(common/'basic-read/output.json')
        evidence=read(common/'source-read/output.json')
        voices={c['id']:VOICES[c['voice']] for c in evidence['cast']}
        ctx={'基础场景':structure,'可用素材的观察':evidence}
        if transfer:ctx['辨识线索']=read(common/'reference-read/output.json')['recognition']
        save(out/'context.json',ctx)
        base=BRIEF+'\n'+compact(ctx)
        media=[common/'source.mp4',common/'index.jpg']
        start_path=out/'began.json'
        if not start_path.exists():save(start_path,{'t':time.time()})
        events=[]
        def act(tag,question,schemas,check,files):
            t=time.time()
            name,args,_=native_action(g,'edit-'+tag,base+'\n'+question,schemas,check,media=files,limit=2700,attempts=6)
            events.append({'stage':tag,'tool':name,'at':t,'end':time.time(),'args':args})
            save(out/'events.json',events)
            return name,args
        def dub_only(name,a):check_dub(a)
        _,dub=act('01-write','先看连续素材，设计完整的新对白。调用 write_dialogue。lead 和 after 的单位都是成片帧（30fps）；按动作留呼吸。请勿在台词中写动作说明。',[DUB],dub_only,media)
        pending_cuts=None;note=''
        for v in range(REVISIONS+1):
            stage=out/f'v{v+1}';stage.mkdir(exist_ok=True)
            save(stage/'dialogue.json',dub)
            clock=assemble_audio(out,stage,dub,voices);total=clock['total']
            def verify(name,a):
                if name=='cut_picture':check_cut(a['cuts'],total,count)
                if name=='write_dialogue':check_dub(a)
            timing=compact({'total':total,'lines':[{k:l[k] for k in ('actor','text','at','end','after')} for l in clock['lines']]})
            if pending_cuts is None:
                _,plan=act(f'{v+1}-cut','实配音已合成，以下均为成片绝对帧，end不含。请结合源视频、开口和实际句长安排画面。调用 cut_picture。at 只写起点，不写结束哨兵。'+timing+'\n'+note,[CUTS],verify,media)
            else:plan=pending_cuts
            executed=render(stage,source,plan['cuts'],total)
            save(stage/'cut-plan.json',plan)
            q='附件是刚才的实际带声成片。读真实画面与声音、对照每句说者和开口、转折、是否重播同一明显动作。合适就 freeze。'+('若确有可改善问题，可 cut_picture 重新提交时间线，或 write_dialogue 整体提交含修正的对白。' if v<REVISIONS else '本次最后一轮，只能冻结。请如实记录未决之处。')+'当前实配时间 '+timing+'\n实际剪辑区间 '+compact(executed)
            name,payload=act(f'{v+1}-review',q,[STOP,CUTS,DUB] if v<REVISIONS else [STOP],verify,[stage/'review.mp4'])
            if name=='freeze':
                save(out/'freeze.json',{'version':v+1,'script':sha(stage/'dialogue.json'),'film':sha(stage/'cut.mp4'),'at':time.time(),'duration_frames':total,'observation':payload,'last_budget_round':v==REVISIONS})
                return
            if name=='write_dialogue':
                dub=payload;pending_cuts=None;note='这是看完上一版后的改词版，请依据最新实配音重新剪。'
            else:pending_cuts=payload
        raise RuntimeError('budget ended without a disposition')
if __name__=='__main__':
    root=Path(sys.argv[1]).resolve()
    with ThreadPoolExecutor(2) as pool:
        fs=[pool.submit(run,root,mode) for mode in (False,True)]
        for f in fs:f.result()
