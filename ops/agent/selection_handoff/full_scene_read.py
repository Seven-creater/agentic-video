"""Page through every scene for dialogue evidence when lexical retrieval leaves a gap."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
from source_pool_search import Catalog
from model_request import Gateway
from action_io import checked_json,compact
from media_tools import read,save

def digest(cat,scene):
    keys=cat.groups[scene]
    def priority(k):
        w=cat.windows[k]; s=w['speech']; full=w['action']+' '+s
        strong=('交替','接话','回话','轮流','轮番','一问一答','你来我往','问答','正反打','回应','答话','对谈','对话','交谈','交流')
        penalty=('无明显','未见','仅一','难判断','不适合','闭合','不清晰','未开口','旁白','遮挡','进食')
        return 3*sum(t in s for t in strong)+sum(t in full for t in strong)-2*sum(t in s for t in penalty)
    ordered=sorted(keys,key=priority,reverse=True)
    picks=[ordered[0]]
    second=next((k for k in ordered[1:] if abs(cat.windows[k]['start']-cat.windows[picks[0]]['start'])>5),None)
    if second:picks.append(second)
    return [scene,cat.scenes[scene][1].split('|内容')[0].split('地点：')[-1][:76],
            [[k,cat.windows[k]['action'][:70],cat.windows[k]['speech'][:50]] for k in picks]]

def project(ref):
    return {k:ref[k] for k in ('scenes','roles','exchange')}

def run(root,cat):
    r=project(read(root/'reference.json'));g=Gateway(root);g.set_budget('all-',12,340000)
    ids=sorted(cat.groups);parts=[ids[i:i+60] for i in range(0,len(ids),60)]
    def page(i,ids):
        rows=[digest(cat,k) for k in ids];offered={x[0] for row in rows for x in row[2]}
        p="""这是动画素材库一页，每条给同一场的场地以及最多两条可查原窗。为参考找高质量对应，优先同类空间，两个可区分的人物之间有主动发话与回应关系，双方原本有真实交谈的可能。参考中的身份可由动画中的地位、站位或交谈姿态表现。在库里不必找原时代、同色衣、同剧情或相同情绪。严防两人同框但只有一人在说或笑、吃、叫。返回最多两个最值得看连续原片的窗，均不足可空。不要跨页猜编号。只输出 JSON {"ids":["原窗号"],"why":"短句"}。参考："""+compact(r)+'。目录：'+compact(rows)
        v=checked_json(g,'all-page-'+str(i),p,lambda x:isinstance(x.get('ids'),list) and len(x['ids'])<=2 and all(k in offered for k in x['ids']),limit=1100,attempts=2)
        return {'page':i,'scenes':ids,'choice':v['ids'],'why':v['why']}
    with ThreadPoolExecutor(3) as ex:
        jobs=[ex.submit(page,i,rows) for i,rows in enumerate(parts)]
        results=[j.result() for j in jobs]
    save(root/'full-catalog-read.json',results)
if __name__=='__main__':run(Path(sys.argv[1]),Catalog(read(Path(os.environ['VIDEO_CATALOG']))))
