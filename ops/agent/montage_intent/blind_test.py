"""Anonymize the frozen outputs, observe each alone and match randomized pairs in both orientations."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import random
from media_tools import read,save,sha,proxy,pair
from model_request import Gateway
from experiment import TARGETS,GROUPS,observation

def freeze(root):
    publication=root/'frozen.json'
    entries=[]
    allruns=[g+'-'+t for g in GROUPS for t in TARGETS]
    random.Random(693778).shuffle(allruns)
    media=root/'blind-media'
    media.mkdir(exist_ok=True)
    for idx,run in enumerate(allruns):
        folder=root/'runs'/run
        record=read(folder/'final.json')
        if record['final_version']<0:raise RuntimeError(run+' did not produce a film')
        film=folder/f'v{record["final_version"]}'/'film.mp4'
        label=f'P{idx+1:02}'
        versions=[{'version':i,'sha256':sha(folder/f'v{i}'/'film.mp4')} for i in range(record['versions'])]
        assert all(v['sha256']==read(folder/f'v{v["version"]}'/'edit.json')['sha256'] for v in versions)
        entries.append({'alias':label,'run':run,'source':str(film),'sha256':sha(film),'versions':versions})
    if publication.exists():assert read(publication)==entries
    else:save(publication,entries)
    return entries

def setup(root,entries):
    media=root/'blind-media'
    selected={row['run']:row for row in entries}
    jobs=[]
    for row in entries:
        for mode in ['silent','av']:
            out=media/f'{row["alias"]}-{mode}.mp4'
            if not out.exists():proxy(Path(row['source']),out,silent=mode=='silent')
            jobs.append({'key':row['alias']+'-'+mode,'type':'free','mode':mode,'media':str(out),'sha256':sha(out),'alias':row['alias']})
    order=[]
    for group in GROUPS:
        for mode in ['silent','av']:
            for reverse in [False,True]:
                a,b=(selected[group+'-'+k] for k in TARGETS)
                if reverse:a,b=b,a
                order.append((group,mode,a,b,False))
    # Unlabelled identity controls. The metadata and experiment labels never reach the judge.
    for mode in ['silent','av']:
        for k in ['G00-show','G11-doubt']:
            row=selected[k];order.append(('control',mode,row,row,True))
    random.Random(98073).shuffle(order)
    for i,(group,mode,a,b,identical) in enumerate(order,1):
        key=f'B{i:02}'
        out=media/(key+'.mp4')
        if not out.exists():pair(Path(a['source']),Path(b['source']),out,silent=mode=='silent',low=True)
        jobs.append({'key':key,'type':'match','group':group,'mode':mode,'left':a['run'],'right':b['run'],
                     'identical':identical,'media':str(out),'sha256':sha(out)})
    random.Random(34198).shuffle(jobs)
    return jobs

def evaluate(root,gateway,job):
    output=root/'judgments'/(job['key']+'.json')
    if output.exists():return
    mode='这次只看画面。' if job['mode']=='silent' else '这次可看画面并听音轨。'
    if job['type']=='free':
        prompt=mode+'你第一次看到这条短片。按时间简述在场的角色、物件、动作和可见态度的变化，并指出不确定之处。请不要猜作者要求。返回简短 JSON，字段为 观察、依据、未知。'
    else:
        prompt=mode+'同屏左、右是两条短片，左右不是同一场景的两个人。逐侧判断观众更容易读成哪一种意图。编码 SHOW=热心展示，DOUBT=买方起疑，BOTH=两种同样合理，UNKNOWN=看不清或都没有。允许左右相同，不要求一一配对。依据画面举一处动作或镜头关系并给近似时刻。只输出 JSON {"left":"编码","right":"编码","evidence_left":"简短具体依据","evidence_right":"简短具体依据","uncertain":"不确定或无"}。'
    response=gateway.call('blind-'+job['key'],'qwen',prompt,media=[Path(job['media'])],limit=1450)
    parsed=observation(response)
    save(output,parsed)
    print('judged',job['key'],flush=True)

if __name__=='__main__':
    import sys
    root=Path(sys.argv[1]);gateway=Gateway(root)
    entries=freeze(root)
    jobs=setup(root,entries)
    manifest=root/'blind-jobs.json'
    if manifest.exists():assert read(manifest)==jobs
    else:save(manifest,jobs)
    with ThreadPoolExecutor(3) as ex:
        fs=[ex.submit(evaluate,root,gateway,job) for job in jobs]
        for f in as_completed(fs):f.result()

