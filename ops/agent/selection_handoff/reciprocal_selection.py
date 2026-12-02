"""Search a whole library and check source evidence for a reciprocal dialogue scene."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import collections
import os
import sys
import time
from action_io import checked_json,compact
from model_request import Gateway
from media_tools import ff,read,save,inspect,sha
from source_pool_search import Catalog,terms,extract

POLICY="""参考里的衣服颜色、物种、台词和特定表情可随改编变化。空间功能和两人关系要看得出来：谁对谁说、谁掌握主动、对方有没有接话。角色身份的对应可用构图、位置、打扮或行为建立。参考里某个镜头用了正反打，不代表动画必须用相同机位。双方确有说话表演可以承接新词。同框、字幕、点头、张嘴吃喝、喘气、惊叫、笑、发抖或单人持续讲不能充当另一人回答。若画面更像两人并肩看第三者或自说自话，报缺。可查新地方，不能靠想象或写新词补造双方有对白的证据。"""
def rank(cat,queries,skip):
    result=collections.defaultdict(float);best={};winners=[]
    speech_cues='轮流开口 回应对方 交替说话 说话倾听 回话 连续张合 交谈 对坐 面对面交流'.split()
    for query in list(queries)+speech_cues:
        words=terms(query)
        scene_scores=[]
        for scene,keys in cat.groups.items():
            if scene in skip:continue
            place=cat.scenes[scene][1].split('|内容')[0]
            loc=terms(place)
            locscore=sum(cat.weight.get(t,2.0) for t in words & loc)
            def window_score(i):
                wordset=cat.tokens[keys[i]]
                near=set().union(*(cat.tokens[z] for z in keys[max(0,i-1):i+2]))
                return sum(cat.weight[t] for t in words & wordset)+.3*sum(cat.weight[t] for t in words & near)
            scores=[window_score(i) for i in range(len(keys))]
            idx=max(range(len(keys)),key=lambda i:scores[i])
            if scores[idx]+locscore>0:
                scene_scores.append((scores[idx]+.45*locscore,scene,idx))
        scene_scores.sort(key=lambda x:(-x[0],x[1]))
        for n,(score,scene,idx) in enumerate(scene_scores[:24]):
            result[scene]+=1/(8+n)
            if score>best.get(scene,(-1,))[0]:best[scene]=(score,idx)
        for score,scene,idx in scene_scores[:2]:
            if scene not in winners:winners.append(scene)
    order=sorted(result,key=lambda s:(-result[s],s))[:20]
    for s in winners:
        if s not in order:order.append(s)
    rows=[]
    for scene in order[:42]:
        keys=cat.groups[scene];i=best[scene][1]
        loc=cat.scenes[scene][1].split('|内容')[0].split('地点：')[-1][:160]
        rows.append({'id':scene,'place':loc,'evidence':[(k,cat.windows[k]['action'][:125],cat.windows[k]['speech'][:95]) for k in keys[max(0,i-1):i+2]]})
    return rows

def retrieve(folder,cat,w,start,end):
    meta=cat.windows[w];start=max(0,start);raw=extract(folder,meta['source'],start,end,'source-'+w.replace(':','_'),False)
    proxy=raw.with_name(raw.stem+'-view.mp4')
    if not proxy.exists():ff('-i',raw,'-vf','fps=15,scale=704:-2','-map','0:v:0','-map','0:a:0?','-c:v','libx264','-preset','veryfast','-crf','22','-c:a','aac','-b:a','80k',proxy)
    return raw,proxy
def watch(root,cat,g,wave,w,output_limit=1500):
    scene=w.split(':')[0];x=cat.windows[w];mid=(x['start']+x['end'])/2
    keys=cat.groups[scene]
    source_end=max(y['end'] for y in cat.windows.values() if y['source']==x['source'])
    start=max(0,min(mid-13,source_end-26));end=min(source_end,start+26)
    raw,proxy=retrieve(root,cat,w,start,end)
    prompt="""只看附件连续原片，自由识别当地场所、人物相对位置、双方实际在做什么。特别检查有没有发生真正来回的对话。逐句原意无关。不能把字幕、有人张着嘴、背景歌声、叫声、笑、吞咽或被动反应单独算作接话。需要看见对谁发言、嘴和身体怎样变化、对方是否有独立的回话。若头盔看不见嘴，可凭其他明确交谈证据交代限制，不能编口型。按附件相对秒标记，不确定就写不确定。必须依据源画面，不得猜测参考片是谁。JSON 对象 place（空间及其依据）、pair（两个说者外观和彼此关系）、exchange（yes/no/uncertain）、turns 数组（仅确实有证据的轮次；每项 a,b 相对起止秒、who 外观、to 对象、sign 开口/说话的动态证据）、other（无法排除的其他人在说或非对白解释）、limits。去掉片头片尾和非对话范围。附件长度 """+f"{end-start:.2f} 秒。"
    def check(v):
        return isinstance(v.get('turns'),list) and str(v.get('exchange','')).lower() in ('yes','no','uncertain') and all(v.get(k) is not None for k in ('place','pair','other','limits')) and all(isinstance(t,dict) and all(k in t for k in ('a','b','who','to','sign')) and isinstance(t['a'],(int,float)) and isinstance(t['b'],(int,float)) and 0<=t['a']<t['b']<=end-start+.04 for t in v['turns'])
    try:
        facts=checked_json(g,'sel-watch-'+w.replace(':','_'),prompt,check,[proxy],limit=output_limit,attempts=2)
    except ValueError:
        # Missing source evidence must not discard other completed observations or become a positive.
        folder=root/'ledger'/('sel-watch-'+w.replace(':','_')+'-fix1')
        if not (folder/'rejected.json').exists():raise
        facts={'place':'未核实','pair':'未核实','exchange':'uncertain','turns':[],'other':'未获得有效观察','limits':'两次结构化观察未完成；不能凭目录提交。'}
    return {'id':w,'source_sha':x['source_sha'],'start':start,'end':end,'raw':raw.name,'proxy':proxy.name,'observed':facts}

def run(root,catpath):
    cat=Catalog(read(catpath));r=read(root/'reference.json');g=Gateway(root);g.set_budget('sel-',36,550000)
    statefile=root/'selection.json'
    state=read(statefile) if statefile.exists() else {'start':time.time(),'waves':[],'seen':[],'result':None,'catalog_sha':sha(catpath)}
    for wave in range(len(state["waves"])+1,4):
        if state['result']:return
        prior=state['waves'][-1]['decision'] if state['waves'] else {}
        queries=r['queries'] if not prior else prior['search']
        skip={c['id'].split(':')[0] for c in state['seen']}
        rows=rank(cat,queries,skip);save(root/f'menu-{wave}.json',rows)
        offered={e[0] for row in rows for e in row['evidence']}
        prompt="你是选材师。全库按地点、行动和说话索引召回。选出至多三个不同场次的原窗编号实看。根据描述选最有可能的同场双人真实交谈片段，并兼顾大致场地和主次角色；目录是线索，过后会看连续原片。\n"+POLICY+"\n参考："+compact(r)+"\n前一轮缺口："+compact(prior.get('reason',''))+"\n候选："+compact(rows)+"\n输出 JSON，watch 字符串数组，每项是 evidence 中的一个原窗完整编号；reason 一句话。"
        def picks(v):
            ids=v.get('watch',[]);return 1<=len(ids)<=3 and all(w in offered for w in ids) and len({w.split(':')[0] for w in ids})==len(ids)
        chosen=checked_json(g,f'sel-choose-{wave}',prompt,picks,limit=850)
        with ThreadPoolExecutor(3) as pool:
            new=[f.result() for f in [pool.submit(watch,root,cat,g,wave,w) for w in chosen['watch']]]
        state['seen'].extend(new)
        data=[{k:c[k] for k in ('id','observed')} for c in state['seen']]
        def witnessed(c):
            turns=c['observed']['turns']
            return c['observed']['exchange'].lower()=='yes' and len({str(t['who']).strip() for t in turns})>=2
        eligible=[c['id'] for c in state['seen'] if witnessed(c)]
        prompt="参照下面三项逐个判断场地能否承接参考、人物关系能否承接、实看是否证实两人说和答。只有三项都有可靠画面支持才交预选。若原片只是两位朋友闲聊，必须找出能承接此参考主动评价/对方回应的画面依据；没有就继续搜或报缺。请勿要求同款服饰、原台词或表情。候选冻结后会有人看原片。"+POLICY+"\n参考："+compact(r)+"\n已观测："+compact(data)+"\n至少有双向说话观测的候选："+compact(eligible)+f"。本轮{wave}/3。输出 JSON，action 选 submit/search/gap，id 为拟交付或最接近的已看编号，a,b 为所选连续区间相对秒（在submit时含双方有证据的完整话轮），scene_fit,cast_fit,dialogue_fit,reason 简写依据或差距，search 为下轮若需要的通用短查询词数组。若未找到可报缺，最后一轮只能报缺或交付。"
        def valid(v):
            action=v.get('action');wid=v.get('id');c=next((x for x in state['seen'] if x['id']==wid),None)
            if not all(k in v for k in ('scene_fit','cast_fit','dialogue_fit','reason')):return False
            if action=='search':return wave<3 and isinstance(v.get('search'),list) and len(v['search'])>0
            if action=='gap':return c is not None
            if action!='submit' or not c or wid not in eligible:return False
            a,b=v.get('a'),v.get('b')
            if not isinstance(a,(int,float)) or not isinstance(b,(int,float)) or not 0<=a<b<=c['end']-c['start']+.04:return False
            turns=c['observed']['turns'];return len({str(t['who']).strip() for t in turns if max(a,t['a'])+.18<min(b,t['b'])})>=2
        decision=checked_json(g,f'sel-decide-{wave}',prompt,valid,limit=1500,attempts=3)
        state['waves'].append({'choose':chosen,'decision':decision})
        if decision['action']!='search':state['result']=decision;state['end']=time.time()
        save(statefile,state)
        if state['result']:return
if __name__=='__main__':run(Path(sys.argv[1]),Path(os.environ['VIDEO_CATALOG']))
