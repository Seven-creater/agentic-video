"""Publish films under random labels only after both production ledgers are frozen."""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from PIL import Image,ImageDraw,ImageFont
from media_tools import ff,inspect,sha,read,save

def receipts(d):
    records=[];tokens=tools=0
    for p in sorted(d.glob('ledger/*/response*.json')):
        wire=read(p);result=wire['response'];usage=result.get('usage') or {}
        calls=[c['function']['name'] for choice in result.get('choices',[]) for c in (choice['message'].get('tool_calls') or [])]
        records.append({'step':p.parent.name,'tokens':usage.get('total_tokens',0),'requests':1,'native_proposals':calls,'provider_seconds':wire.get('seconds'),'rejected':(p.parent/'rejected.json').exists()})
    return {'tokens':sum(x['tokens'] for x in records),'requests':len(records),'proposals':sum(len(x['native_proposals']) for x in records),'records':records,'provider_seconds':round(sum(x['provider_seconds'] or 0 for x in records),2)}

def header(file,listen):
    img=Image.new('RGB',(1920,76),'#17191b');draw=ImageDraw.Draw(img)
    font=ImageFont.truetype('/System/Library/Fonts/Hiragino Sans GB.ttc',33)
    for i,label in enumerate(('甲','乙')):
        title=f'{label}     '+('正在听' if listen==label else '静音')
        draw.text((480+960*i,37),title,fill='#ffffff' if listen==label else '#bebebe',font=font,anchor='mm')
    img.save(file)

def side_by_side(out,film,counts,label):
    idx=('甲','乙').index(label)
    hdr=out/('header-'+str(idx)+'.png');header(hdr,label)
    inputs=['-i',film['甲'],'-i',film['乙'],'-loop','1','-framerate','30','-i',hdr]
    filters=[]
    for i,key in enumerate(('甲','乙')):
        filters.append(f'[{i}:v]scale=960:540,setsar=1,tpad=stop_mode=add:stop_duration=90:color=black,trim=end_frame={counts[label]},setpts=PTS-STARTPTS[v{i}]')
    filters+=['[2:v]format=yuv420p[hdr]','[v0][v1]hstack=inputs=2[panels]','[hdr][panels]vstack=inputs=2:shortest=1[v]']
    f=out/('听'+label+'.mp4')
    ff(*inputs,'-filter_complex',';'.join(filters),'-map','[v]','-map',f'{idx}:a:0','-c:a','copy','-c:v','libx264','-crf','19','-preset','veryfast','-pix_fmt','yuv420p','-movflags','+faststart',f)
    assert int(inspect(f)[0]['nb_frames'])==counts[label]
    return f

def publish(root):
    common=root/'共享';out=root/'匿名看片';out.mkdir(exist_ok=True)
    private=root/'分组密钥.json'
    for name in ('run-on','run-off'):assert (root/name/'freeze.json').is_file()
    if not private.exists():
        labels=['run-on','run-off'];secrets.SystemRandom().shuffle(labels)
        with private.open('x') as f:json.dump(dict(zip(('甲','乙'),labels)),f,ensure_ascii=False)
    mapping=read(private);results={};film={};counts={}
    for label,name in mapping.items():
        d=root/name;fr=read(d/'freeze.json');v=d/f'v{fr["version"]}'
        assert sha(v/'cut.mp4')==fr['film']
        film[label]=out/(label+'.mp4');shutil.copyfile(v/'cut.mp4',film[label]);counts[label]=fr['duration_frames']
        stats=receipts(d); stats['elapsed']=round(fr['at']-read(d/'began.json')['t'],2)
        events=read(d/'events.json');stats.update({'executed_tools':[e['tool'] for e in events],'tool_count':len(events),'rejected_responses':sum(r['rejected'] for r in stats['records']),'tts_success':len(list((d/'speech').glob('*.wav'))),'tts_failure':len(read(d/'tts-initial-attempts.json')['attempts']) if (d/'tts-initial-attempts.json').exists() else 0,'drafts':fr['version'],'cuts':len(read(v/'executed-cuts.json')),'final_lines':len(read(v/'clock.json')['lines']),'frames':counts[label],'model':list({read(p)['response'].get('model') for p in d.glob('ledger/*/response.json')})})
        results[label]=stats
    for label,s in mapping.items():side_by_side(out,film,counts,label)
    # Decode both audio tracks and encode once to avoid AAC priming gaps between the two passes.
    ff('-i',out/'听甲.mp4','-i',out/'听乙.mp4','-filter_complex','[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]','-map','[v]','-map','[a]','-c:v','libx264','-preset','veryfast','-crf','18','-c:a','aac','-b:a','128k','-pix_fmt','yuv420p','-movflags','+faststart',out/'双版并排.mp4')
    shared={}
    for d in ('reference-read','source-read','basic-read'):
        r=receipts(common/d);t=read(common/d/'time.json');r['elapsed']=round(t['end']-t['start'],2);shared[d]=r
    save(root/'匿名成本.json',{'arms':results,'shared':shared,'budget_per_arm':{'glm_requests':22,'glm_tokens':250000,'allowed_revisions':2},'wall_time_definition':'每组首次编剧请求前至本组冻结，含TTS首次失败、恢复和等待；不含共享准备和匿名包装。两组并行。'})
    for png in out.glob('header-*.png'):png.unlink()
if __name__=='__main__':publish(Path(sys.argv[1]).resolve())
