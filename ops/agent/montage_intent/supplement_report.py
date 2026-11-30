"""Publish the single-film blind control and its costs without modifying the original test scores."""
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
import shutil
from media_tools import read,save,sha
from experiment import GROUPS,TARGETS
from publish import ledger

def publish(root,out):
    jobs=read(root/'single-jobs.json');mapping={r['alias']:r['run'] for r in read(root/'frozen.json')}
    rates={};rows=[]
    for j in jobs:
        raw=read(root/'single-judgments'/(j['key']+'.json'))
        request=read(root/'ledger'/('single-'+j['key'])/'request.json')
        assert request['media']==[j['sha256']+'.mp4'] and sha(Path(j['media']))==j['sha256']
        x=raw.get('observation',{});word=x.get('类别','') if raw.get('status')=='ok' and isinstance(x,dict) else ''
        label=word if word in ['热心展示','买方起疑','两者均可','不明确'] else '缺测'
        g,t=mapping[j['alias']].split('-');mode=j['mode']
        grouped=rates.setdefault(g,{}).setdefault(mode,{}).setdefault(t,{})
        grouped[str(j['order'])]=label
        rows.append({'group':g,'target':t,'mode':mode,'order':j['order'],'key':j['key'],'label':label,'evidence':x.get('画面依据','') if isinstance(x,dict) else str(x)})
    lines=['# Qwen 单片盲判补测','','[实验条件与主评](实跑结果.md) · [补测口径](单片补测口径.md)','','每版、每种模式独立看两次并调换候选意图的列出顺序。两次均命中真实意图才算该版本命中。两版各自都命中才算该组成对可辨。每格呈现两次原判，顺序依次为先列展示、先列起疑。','',
     '| 组 | 展示·静音 | 起疑·静音 | 展示·带声 | 起疑·带声 | 静音成对命中 | 带声成对命中 |','|---|---|---|---|---|---|---|']
    scores={}
    short={'热心展示':'展示','买方起疑':'起疑','两者均可':'两可','不明确':'不明','缺测':'缺测'}
    for g in GROUPS:
        cells=[];scores[g]={}
        for m in ['silent','av']:
            paired=True
            for t in TARGETS:
                v=[rates[g][m][t][str(i)] for i in (0,1)]
                cells.append(' / '.join(short[q] for q in v));paired=paired and v==[TARGETS[t]]*2
            scores[g][m]=paired
        lines.append('| '+' | '.join([g,*cells,'是' if scores[g]['silent'] else '否','是' if scores[g]['av'] else '否'])+' |')
    calls=ledger(root)
    extra=[v for k,values in calls.items() if k.startswith('single-') for v in values]
    used=sum(v['tokens'] or 0 for v in extra);primary=read(root/'scores.json')
    lines+=['',f"补测 {len(extra)} 次 Qwen 请求，{used:,} token。加上原定 {primary['evaluation_requests']} 次、{primary['evaluation_tokens']:,} token，所有冻结后评测合计 {len(extra)+primary['evaluation_requests']} 次、{used+primary['evaluation_tokens']:,} token。每组补测同样 8 次。",'','| 看片号 | 组 | 目标 | 模式 | 读法 | 画面依据（模型回包） |','|---|---|---|---|---|---|']
    for r in sorted(rows,key=lambda v:(v['group'],v['target'],v['mode'],v['order'])):
        lines.append('| '+' | '.join([r['key'],r['group'],TARGETS[r['target']],'静音' if r['mode']=='silent' else '带声',r['label'],str(r['evidence']).replace('|','／').replace('\n',' ')])+' |')
    (out/'单片盲判.md').write_text('\n'.join(lines)+'\n')
    save(root/'single-scores.json',{'stable_pairs':scores,'requests':len(extra),'tokens':used,'responses':rows,'labels':rates})
    save(root/'complete-accounting.json',calls)
    with ZipFile(out/'单片补测回执.zip','w',ZIP_DEFLATED) as z:
        for pattern in ['single-jobs.json','single-scores.json','complete-accounting.json','ledger/single-*/*.json','single-judgments/*.json']:
            for f in sorted(root.glob(pattern)):z.write(f,str(f.relative_to(root)))
        for f in [out/'单片补测口径.md',Path(__file__),Path(__file__).with_name('single_judge.py')]:z.write(f,f.name)

if __name__=='__main__':
    import sys
    publish(*map(Path,sys.argv[1:3]))

