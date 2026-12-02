"""Export the matched videos and reproducible shot-level change and usage tables."""
from pathlib import Path
import hashlib
import json
import shutil
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED
from html import escape
from urllib.parse import quote

from PIL import Image,ImageDraw,ImageFont
from media_tools import TOTAL,FPS,ff,read,save,sha,inspect,pair,expand,subrows,audio_hash
from experiment import GROUPS,TARGETS

def pretty(rows):
    return '、'.join(f"{r['source']}[{r['start']},{r['start']+r['frames']})" for r in rows) or '无'
def bycut(rows):
    pos=0;parts=[]
    for i,row in enumerate(rows,1):
        end=pos+row['frames']
        parts.append(f"{i}. {pos}–{end} → {pretty([row])}")
        pos=end
    return '；'.join(parts)
def diff(old,new):
    before,after=expand(old),expand(new)
    assert len(before)==len(after)
    changes=[];start=None
    for i in range(len(before)+1):
        different=i<len(before) and before[i]!=after[i]
        if different and start is None:start=i
        if not different and start is not None:
            changes.append((start,i));start=None
    return changes
def which(rows,a,b):
    pos=0;used=[]
    for i,r in enumerate(rows,1):
        if max(a,pos)<min(b,pos+r['frames']):used.append(i)
        pos+=r['frames']
    return '/'.join(str(i) for i in used)
def ledger(root):
    costs={}
    for f in sorted((root/'ledger').glob('*/response*.json')):
        row=read(f);response=row['response'];u=response.get('usage') or {}
        c=(response.get('choices') or [{}])[0]
        costs.setdefault(f.parent.name,[]).append({'tokens':u.get('total_tokens'),'input':u.get('prompt_tokens'),'output':u.get('completion_tokens'),
            'provider_model':response.get('model'),'elapsed_seconds':row['seconds'],'reason':c.get('finish_reason'),
            'tools':[t['function']['name'] for t in c.get('message',{}).get('tool_calls') or []],
            'error':response.get('error'),'request_id':response.get('id')})
    return costs
def summary(root):
    calls=ledger(root);stats={}
    for group in GROUPS:
        for target in TARGETS:
            key=group+'-'+target
            sessions=[v for n,rows in calls.items() if n.startswith(key+'-') for v in rows]
            trace=read(root/'runs'/key/'trace.json')
            end=read(root/'runs'/key/'final.json')
            records=[read(root/'runs'/key/f'v{i}'/'edit.json') for i in range(end['versions'])]
            metric={'tokens':sum(s['tokens'] or 0 for s in sessions),'requests':len(sessions),
                 'proposals':sum(len(s['tools']) for s in sessions),'ok':sum('result' in e for e in trace),'rejects':sum('error' in e and 'tool' in e for e in trace),
                 'no_call':sum(e['proposals']==0 for e in trace),'watches':end['watches'],'versions':len(records),'status':end['status'],
                 'trials':sum(e.get('tool')=='audition_patch' and 'result' in e for e in trace),
                 'adopted':sum(e.get('tool')=='adopt_patch' and 'result' in e for e in trace),
                 'first_cuts':len(records[0]['cuts']),'final_cuts':len(records[-1]['cuts']),
                 'first_to_final_changed_frames':sum(b-a for a,b in diff(records[0]['cuts'],records[-1]['cuts']))}
            assert metric['tokens']==end['tokens']
            stats[key]=metric
    return calls,stats
def detailed(root,out,calls,stats):
    lines=['# 每一刀和每一次调用','','时间轴单位为帧，30 fps，所有区间左闭右开。K、R 是固定的两个连续素材。有效改动直接比较逐帧源标识。未采用试剪只计入试剪成本。工具提议和成功数与模型请求分别统计。']
    for g in GROUPS:
        for t in TARGETS:
            run=g+'-'+t;d=root/'runs'/run
            lines+=['',f'## {g} · {TARGETS[t]}','','| 轮 | 工具 | 决策 token | 观察 token | 实际回执 |','|---:|---|---:|---:|---|']
            trace=read(d/'trace.json')
            for e in trace:
                n=e['turn']-1
                cost=lambda key:sum(r['tokens'] or 0 for r in calls.get(run+'-'+key,[]))
                result=e.get('result',{});detail=e.get('error','')
                if 'version' in result:detail='保存 v'+str(result['version'])
                if 'candidate' in result:detail=f"试剪区间 [{e['args']['left']},{e['args']['right']})，{pretty(e['args']['cuts'])}"
                if 'kept_version' in result:detail='保留 v'+str(result['kept_version'])
                if e.get('tool')=='inspect_source' and 'result' in e:detail='观察 '+e['args']['source']+str([e['args']['start'],e['args']['end']])
                detail=str(detail).replace('|','／').replace('\n',' ')
                lines.append(f"| {n+1} | {e.get('tool','未形成单一调用')} | {cost('decision'+str(n)):,} | {sum(cost(k+str(n)) for k in ('read','look','try')):,} | {detail} |")
            prev=None
            for i in range(stats[run]['versions']):
                r=read(d/f'v{i}'/'edit.json');rows=r['cuts']
                lines+=['',f'**v{i}，{len(rows)} 刀。** '+bycut(rows)]
                if prev:
                    ranges=diff(prev,rows)
                    for a,b in ranges:
                        lines.append(f"- 成片 [{a},{b})，{a/FPS:.2f}～{b/FPS:.2f} 秒。旧第 {which(prev,a,b)} 刀 {pretty(subrows(prev,a,b))} → 新第 {which(rows,a,b)} 刀 {pretty(subrows(rows,a,b))}。")
                prev=rows
            for f in sorted(d.glob('try*/proposal.json')):
                p=read(f);turn=int(f.parent.name[3:])+1
                adopted=any(e['turn']>turn and e.get('tool')=='adopt_patch' and 'result' in e for e in trace[:next((j for j,e in enumerate(trace) if e['turn']>turn and e.get('tool') in ('audition_patch','submit_edit') and 'result' in e),len(trace))])
                lines+=['',f"第 {turn} 轮备选 [{p['left']},{p['right']})，{pretty(p['cuts'])}。"+('已采用。' if adopted else '没有通过采用备选工具进入当前时间轴。')]
    (out/'逐轮工具与剪点.md').write_text('\n'.join(lines)+'\n')

def publish_media(root,out):
    out.mkdir(exist_ok=True,parents=True)
    media=out/'成片';media.mkdir(exist_ok=True)
    pairfiles=[]
    for group in GROUPS:
        films=[]
        for target,label in TARGETS.items():
            folder=root/'runs'/(group+'-'+target)
            end=read(folder/'final.json')
            final=folder/f'v{end["final_version"]}'/'film.mp4'
            dest=media/(group+'_'+label+'.mp4')
            shutil.copyfile(final,dest);films.append(dest)
            if end['versions']>1:shutil.copyfile(folder/'v0/film.mp4',media/(group+'_'+label+'_首剪.mp4'))
            for version in range(1,end['final_version']):
                shutil.copyfile(folder/f'v{version}'/'film.mp4',media/(group+'_'+label+f'_修订{version}.mp4'))
            for comparison in sorted(folder.glob('try*/pair.mp4')):
                turn=int(comparison.parent.name[3:])+1
                shutil.copyfile(comparison,media/(group+'_'+label+f'_第{turn}轮局部试剪.mp4'))
        dest=out/(group+'_双版并排.mp4');pair(*films,dest);pairfiles.append(dest)
        assert audio_hash(dest)==audio_hash(root/'input/line.m4a')
    title_font=ImageFont.truetype('/System/Library/Fonts/STHeiti Medium.ttc',27)
    target_font=ImageFont.truetype('/System/Library/Fonts/STHeiti Light.ttc',23)
    with tempfile.TemporaryDirectory() as td:
        temp=Path(td)
        for i,(group,(ev,loc)) in enumerate(GROUPS.items()):
            title=Image.new('RGB',(1280,78),'#182824');draw=ImageDraw.Draw(title)
            draw.text((18,7),f"{group}    源帧证据{'开' if ev else '关'}　 局部试剪{'开' if loc else '关'}",font=title_font,fill='#ffffff')
            draw.text((18,46),'热心展示',font=target_font,fill='#d1dfd7');draw.text((658,46),'买方起疑',font=target_font,fill='#d1dfd7')
            header=temp/f'{i}.png';title.save(header)
            ff('-i',pairfiles[i],'-loop',1,'-framerate',30,'-i',header,'-filter_complex','[1:v][0:v]vstack=inputs=2:shortest=1,format=yuv420p[v]',
               '-map','[v]','-frames:v',TOTAL,'-an','-c:v','libx264','-threads',2,'-crf',19,temp/f'{i}.mp4')
        (temp/'list').write_text(''.join(f"file '{i}.mp4'\n" for i in range(4)))
        ff('-f','concat','-safe',1,'-i',temp/'list','-i',root/'input/line.wav','-filter_complex','[1:a]aloop=loop=3:size=120000[a]',
           '-map','0:v:0','-map','[a]','-c:v','copy','-c:a','aac','-b:a','96k','-movflags','+faststart',out/'四组同声对照.mp4')
    assert int(inspect(out/'四组同声对照.mp4')[0]['nb_frames'])==600
    page=['<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>同声双意图</title><style>body{max-width:1100px;margin:30px auto;padding:0 18px;background:#faf9f6;color:#25332b;font:16px/1.55 system-ui}video{width:100%;background:#172324}section{margin:34px 0}a{color:#17674f}</style><h1>同一句话，两种剪法</h1><p>每段 5 秒。左边为热心展示，右边为买方起疑；两边同时使用一条摊主录音。</p><video controls preload="metadata" src="四组同声对照.mp4"></video>']
    for g,(ev,loc) in GROUPS.items():
        page.append(f'<section><h2>{g} · 源帧证据{"开" if ev else "关"}，局部试剪{"开" if loc else "关"}</h2><video controls preload="none" src="{quote(g+"_双版并排.mp4")}"></video><p>')
        for f in sorted(media.glob(g+'_*.mp4')):page.append(f'<a href="{quote("成片/"+f.name)}">{escape(f.stem.split("_",1)[1])}</a>　')
        page.append('</p></section>')
    (out/'看片.html').write_text(''.join(page)+'<p>局部试剪单独播放时，左边为当轮当前版，右边为备选。首剪与中间版按实际提交次数保留。</p></html>')

if __name__=='__main__':
    import sys
    root,out=map(Path,sys.argv[1:3])
    calls,stats=summary(root);save(root/'costs.json',stats)
    detailed(root,out,calls,stats);publish_media(root,out)

