"""Post-freeze check for the left/right confound. Each arm gets eight fresh independent calls."""
from pathlib import Path
import random
import sys
from concurrent.futures import ThreadPoolExecutor,as_completed
from media_tools import read,save,sha
from model_request import Gateway
from experiment import observation

def run_one(root,gateway,job):
    key=job['key']
    dest=root/'single-judgments'/(key+'.json')
    if dest.exists():return
    options=['热心展示','买方起疑']
    if job['order']==1:options.reverse()
    prompt=('这是一条匿名短片。'+('本次静音。' if job['mode']=='silent' else '本次带声。')+
        '按单片观看体验判断。备选类别按本次随机次序为：'+ '、'.join(options)+
        '、两者均可、不明确。如果两个方向都牵强，选不明确。先说实际可见的行为，区分展示物品、单纯惊讶与对商品产生怀疑，再选择这条片最能支持的一个类别。'+
        '看不到那一态度时不要替作者编剧情。请返回 JSON {"画面依据":"一句并注明时刻","类别":"上述四个中文选项中的一个"}。')
    media=Path(job['media'])
    assert sha(media)==job['sha256']
    r=gateway.call('single-'+key,'qwen',prompt,media=[media],limit=700)
    save(dest,observation(r));print('single',key,flush=True)

if __name__=='__main__':
    root=Path(sys.argv[1]);gateway=Gateway(root)
    baseline=[j for j in read(root/'blind-jobs.json') if j['type']=='free']
    assert len(baseline)==16
    jobs=[{**j,'order':order,'key':j['key']+'-'+str(order)} for j in baseline for order in (0,1)]
    random.Random(111763).shuffle(jobs)
    save(root/'single-jobs.json',jobs)
    with ThreadPoolExecutor(3) as ex:
        fs=[ex.submit(run_one,root,gateway,j) for j in jobs]
        for f in as_completed(fs):f.result()

