"""Score anonymous model decisions after freeze, with position controls, costs and technical QA."""
import json
import shutil
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
import cv2
import numpy as np
from experiment import GROUPS,TARGETS
from media_tools import read,save,sha,inspect,expand,audio_hash
from publish import ledger,summary,diff

def judgment(root,job):
    r=read(root/'judgments'/(job['key']+'.json'))
    obj=r.get('observation')
    if r['status']!='ok' or not isinstance(obj,dict):return 'MISSING','MISSING'
    def field(k):
        val=str(obj.get(k,'')).strip().upper()
        return val if val in ('SHOW','DOUBT','BOTH','UNKNOWN') else 'MISSING'
    return field('left'),field('right')

def finalrows(root,run):
    f=root/'runs'/run
    return read(f/f"v{read(f/'final.json')['final_version']}"/'edit.json')['cuts']

def check_frames(root):
    def view(f):
        c=cv2.VideoCapture(str(f));frames=[]
        while True:
            ok,b=c.read()
            if not ok:break
            frames.append(cv2.resize(cv2.cvtColor(b,cv2.COLOR_BGR2GRAY),(128,72),interpolation=cv2.INTER_AREA))
        c.release()
        return np.asarray(frames,dtype='int16')
    sources=read(root/'input/sources.json');src={k:view(v['path']) for k,v in sources.items()}
    checked=[]
    for path in sorted((root/'runs').glob('*/v*/edit.json')):
        e=read(path);f=path.parent/'film.mp4';seq=expand(e['cuts'])
        expect=np.asarray([src[k][j] for k,j in seq]);actual=view(f)
        mae=np.abs(expect-actual).mean(axis=(1,2))
        assert len(actual)==150 and max(mae)<3.0 and sha(f)==e['sha256']
        checked.append({'version':str(path.parent.relative_to(root)),'frames':len(actual),'worst_frame_mae':round(float(max(mae)),3)})
    clock=read(root/'input/clock.json')
    initial_states=set()
    for run in sorted((root/'runs').iterdir()):
        req=read(root/'ledger'/(run.name+'-decision0')/'request.json')
        s=json.loads(req['prompt'][req['prompt'].index('{'):])
        group,target=run.name.split('-')
        assert s.pop('意图')==TARGETS[target]
        s.pop('附图',None)
        assert s['历史']==[] and s['时间轴']==[] and s['刚试看的备选'] is None
        assert req['media']==([sha(root/'input'/(k+'.jpg'))+'.jpg' for k in ('K','R')] if GROUPS[group][0] else [])
        initial_states.add(json.dumps(s,sort_keys=True,ensure_ascii=False))
    assert len(initial_states)==1
    for j in read(root/'blind-jobs.json'):
        media=Path(j['media']);tracks=inspect(media)
        assert sha(media)==j['sha256'] and len(tracks)==(1 if j['mode']=='silent' else 2)
        if j['mode']=='av':assert audio_hash(media)==clock['audio_sha256']
        request=read(root/'ledger'/('blind-'+j['key'])/'request.json')
        assert request['media']==[sha(media)+'.mp4']
    save(root/'technical.json',{'verified_versions':checked,'blind_media_and_requests_match':True,
        'initial_states_match_after_target_and_evidence_switch_removed':True})

def make(root,out):
    calls,stats=summary(root)
    jobs=read(root/'blind-jobs.json')
    mapping=read(root/'frozen.json')
    free_lines=['# 匿名看片回包','','单片先自由描述，只给媒体，不告知意图。配对判读使用不同的独立请求。以下保留模型原始说法，可能有错认。']
    pair_rows=[]
    for j in jobs:
        path=root/'judgments'/(j['key']+'.json')
        raw=read(path)
        if j['type']=='free':
            free_lines+=['',f'## {j["key"]} · {next(x["run"] for x in mapping if x["alias"]==j["alias"])}','',json.dumps(raw['observation'],ensure_ascii=False)]
            continue
        l,r=judgment(root,j);expected=(j['left'].split('-')[1].upper(),j['right'].split('-')[1].upper())
        pair_rows.append({**{k:v for k,v in j.items() if k not in ('media','sha256')},'expected':list(expected),'predicted':[l,r],'correct':(l,r)==expected,
                          'made_distinction':{l,r}=={'SHOW','DOUBT'},'evidence':raw['observation']})
    (out/'匿名读片原话.md').write_text('\n'.join(free_lines)+'\n')
    labels={'SHOW':'展示','DOUBT':'起疑','BOTH':'两者均可','UNKNOWN':'未知','MISSING':'无有效回执'}
    per={}
    lines=['# 同声双意图 · 四组实跑结果','','[并排看片](看片.html) · [逐轮工具与逐刀改动](逐轮工具与剪点.md) · [单片自由复述](匿名读片原话.md) · [预先确定的口径](实验口径.md)','','## Qwen 能否分出两种剪法','','主要判据为同一模式左右换位两次均把两侧认对。表中每格的分母 2 是同一对片的两个摆位。每组只各制作一条热心展示和一条买方起疑。','',
        '| 组 | 源帧证据 | 局部试剪 | 静音归对次数 | 带声归对次数 | 两意图末版配图不同的帧 / 150 |','|---|---|---|---:|---:|---:|']
    for g,(e,l) in GROUPS.items():
        p={}
        for m in ['silent','av']:
            res=[v for v in pair_rows if v['group']==g and v['mode']==m];assert len(res)==2
            p[m]=sum(v['correct'] for v in res)
        p['different_frames']=sum(b-a for a,b in diff(finalrows(root,g+'-show'),finalrows(root,g+'-doubt')))
        per[g]=p
        lines.append(f"| {g} | {'开' if e else '关'} | {'开' if l else '关'} | {p['silent']}/2 | {p['av']}/2 | {p['different_frames']} |")
    controls=[v for v in pair_rows if v['identical']]
    missing=sum('MISSING' in v['predicted'] for v in pair_rows)
    lines+=['',f"相同画面校准共 {len(controls)} 次，其中 {sum(v['made_distinction'] for v in controls)} 次被强分成一个展示、一个起疑。配对判读共 {len(pair_rows)} 次，{missing} 次含缺失或不可解析的标签。原音本身同一句，合法读法包括两边相似或不能判断。",'','## 实际成本与改动','','工具数为 GLM 提议 / 宿主成功；独立列出返回无原生工具的决策轮。每次有效提交会在预算内由同一 GLM 复看；其请求已计入组内 token，不再充当原生工具提议。','','| 组与意图 | 首剪→末版刀数 | 有效修订 | 首末差帧 | 局部试剪/采用 | 原生工具提议/成功 | 无调用决策 | 模型请求 | 总 token | 结束状态 |','|---|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    for run,s in stats.items():
        g,t=run.split('-');lines.append(f"| {g} {TARGETS[t]} | {s['first_cuts']}→{s['final_cuts']} | {s['versions']-1} | {s['first_to_final_changed_frames']}/150 | {s['trials']}/{s['adopted']} | {s['proposals']}/{s['ok']} | {s['no_call']} | {s['requests']} | {s['tokens']:,} | {s['status']} |")
    blind=[v for key,rows in calls.items() if key.startswith('blind-') for v in rows]
    total=sum(s['tokens'] for s in stats.values()); eval_tokens=sum(b['tokens'] or 0 for b in blind)
    lines+=['',f'新增制作合计 {total:,} token。独立 Qwen 评测 {len(blind)} 个模型请求，共 {eval_tokens:,} token。历史共用文字观察复用原缓存，本轮新增成本为 0。没有给 GLM 认可剪法、过去选镜答案、另一意图的时间轴或 Qwen 意见。','',
     '## 左右换位、标签与可见证据','','左右真值和左右读法各自均按左、右排序。个别回包描述的动作与真实画面可能有出入。','','| 片号 | 组 | 模式 | 左/右目标 | Qwen 左/右 | Qwen 看到的依据 |','|---|---|---|---|---|---|']
    for v in sorted(pair_rows,key=lambda x:(x['group'],x['mode'],x['key'])):
        raw=v['evidence'];evidence=' / '.join(str(raw.get(k,'')) for k in ['evidence_left','evidence_right']) if isinstance(raw,dict) else str(raw)
        clean=evidence.replace('|','／').replace('\n',' ')
        lines.append('| '+' | '.join([v['key'],v['group'],'静音' if v['mode']=='silent' else '带声',' / '.join(labels[x] for x in v['expected']),' / '.join(labels[x] for x in v['predicted']),clean])+' |')
    (out/'实跑结果.md').write_text('\n'.join(lines)+'\n')
    save(root/'scores.json',{'per_group':per,'controls_reported_different':sum(v['made_distinction'] for v in controls),'controls_total':len(controls),'pairs':pair_rows,'production_tokens':total,'evaluation_tokens':eval_tokens,'evaluation_requests':len(blind)})
    save(root/'accounting.json',calls)
    with ZipFile(out/'制作及评测回执.zip','w',ZIP_DEFLATED) as z:
        for folder in ['ledger','runs','judgments','input']:
            for f in sorted((root/folder).rglob('*')):
                if f.is_file() and (f.suffix=='.json' or folder=='input'):z.write(f,str(f.relative_to(root)))
        for key in ['frozen','scores','technical','accounting','blind-jobs','costs']:z.write(root/(key+'.json'),key+'.json')
        for f in sorted(Path(__file__).parent.glob('*.py')):z.write(f,'code/'+f.name)
        z.write(out/'实验口径.md','实验口径.md')

if __name__=='__main__':
    import sys
    root,out=map(Path,sys.argv[1:3])
    check_frames(root);make(root,out)

