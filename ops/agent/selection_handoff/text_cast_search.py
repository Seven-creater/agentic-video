"""Select source scenes from catalog text; keep the source audio check outside the decision."""
from pathlib import Path
import os
import re
import sys
import time

from action_io import compact, checked_json
from media_tools import read, save, sha
from model_request import Gateway
from source_pool_search import Catalog, extract, terms

REFERENCE = """只看这个参考，不使用外部作品知识。按故事时空/连续事件分场，同场反打和景别变化仍属一场。相同人物跨场沿用同一短代号，分清离开的、留下的、新入场的。对每场描述空间功能，写实际交流方式，列出按顺序的说者→听者，沉默角色不要编出台词。提炼这个视频让观众认出的铺垫、转折和落点，哪些靠后期台词表现。为每场给少量能在动画文字目录中搜到兼容画面的宽查询，地点外观、情绪、衣着、台词可改。JSON {scenes:[{id:"S1",place:"",roles:["R1","R2"],mode:"dialogue/monologue/narration/action",turns:[["R1","R2"]],queries:["",""]}],role_key:{"R1":"人物"},gag:{setup:"",turn:"",payoff:"",carried_by_dubbing:""}}。只按实际场数填，多个场可各有不同的说话人。"""
def valid_ref(ref):
    scenes = ref["scenes"]
    if not scenes or len({s["id"] for s in scenes}) != len(scenes):
        return False
    for s in scenes:
        if not s["roles"] or not set(s["roles"]) <= ref["role_key"].keys() or not s["queries"]:
            return False
        if s["mode"] not in {"dialogue", "monologue", "narration", "action"}:
            return False
        if s["mode"] == "dialogue":
            if len({t[0] for t in s["turns"] if len(t)==2})<2:
                return False
            if any(len(t)!=2 or t[0]==t[1] or not set(t)<=set(s["roles"]) for t in s["turns"]):
                return False
    return all(ref["gag"].get(k) for k in ("setup","turn","payoff","carried_by_dubbing"))

def read_reference(root, video):
    gateway = Gateway(root)
    gateway.set_budget("reference",2,74000)
    ref = checked_json(gateway,"reference",REFERENCE,valid_ref,[video],limit=1350,attempts=2)
    save(root/"参考任务.json",ref)
    return ref

# Search captions and actions in the full scene descriptions. Suggestions for later
# dubbing occur in a different catalog field and are never credited as actual speech.
PHRASES = ("发问","询问","追问","反问","问道","回答","答道","回应道","答复","回话","解释","说道","反驳","商量","争辩","叮嘱","劝说","对话","交谈")
def cards(cat, scene):
    words = terms(" ".join(scene["queries"]))
    ranked = []
    for sid, keys in cat.groups.items():
        _,_,description=cat.scenes[sid][1].partition("|内容")
        pieces=[x for x in re.split("[。；;\n]",description) if x.strip()]
        def score(txt):
            match = sum(cat.weight.get(t,1) for t in words & terms(txt))
            spoken = sum(w in txt for w in PHRASES)
            quoted = bool(re.search(r'[“「「\x22].{2,40}?[”」\x22]',txt))
            return (spoken + int(quoted)) if scene["mode"]=="dialogue" else 0, match
        snippets=[(" ".join(pieces[i:i+2]),score(" ".join(pieces[i:i+2]))) for i in range(len(pieces))]
        if not snippets:
            continue
        support=max(snippets,key=lambda pair:(min(3,pair[1][0])*2+min(4,pair[1][1]/6),pair[1][1]))
        literal=max(snippets,key=lambda pair:pair[1][1])
        ranked.append((sid,support,literal))
    # Two recall channels prevent projected mood from crowding out strong source speech evidence.
    by_voice=sorted(ranked,key=lambda x:(x[1][1][0],x[1][1][1]),reverse=True)
    by_query=sorted(ranked,key=lambda x:x[2][1][1],reverse=True)
    rows={}
    for voice,query in zip(by_voice,by_query):
        for row,i in ((voice,1),(query,2)):
            if row[0] not in rows:
                rows[row[0]]=row[i][0][:185]
        if len(rows)>=28:
            break
    return rows

CHOICE = """依据参考为每场挑一个最有希望的素材场。参考几场就交付几场，保持每场成员和跨场角色对应；用同一外观贯穿反复出现的参考人物。原作地点可换成具相同交流功能的地点。对白场侧重原片两位讲出有意义的话并互相接，镜头切到、想象气泡、张嘴进食、笑、字幕、可配音标签单独都不证明另一人说过话；选双方发言归属最有来源的候选。原作不必演出参考的情绪、梗或原台词，应说明以后可怎样靠改词承接梗。你只读文本，原声音轨尚待核验。每场独立排序，保留最多两个候选。JSON {scenes:[{id:"对应参考场号", ranked:["素材场号"], why:"实际描述和待验点"}],gag_bridge:""}。不足时 ranked 为空。"""
DETAIL = """现在从以下候选的连续源窗里选最终原片；只读文字。挑一个连续区间，覆盖一人说完及另一人接话的上下文，允许原片本来就有的切镜，禁止跨片头、换人或拼接不相邻画面。宽松处理服色地位和地点细节。一个角色沉默、反应或张嘴不等于有台词。每个参考场用一个连续区间，写全局参考角色到本场素材外观的绑定；同一参考人物跨场复用相同的外观名。允许报缺。JSON {scenes:[{id:"参考场号",first:"首窗号",last:"末窗号",cast:{"参考角色号":"源片可辨外观"},expected_turns:"目录中谁说什么/另一人怎样答、哪些只是推断",gap:"无缺口填空串，有缺口直接写原因并省略窗口"}],gag_bridge:"具体哪一层梗在后期改词承接"}。"""
def pick(root,cat,ref):
    g=Gateway(root)
    g.set_budget("text-",5,62000)
    pages={s["id"]:cards(cat,s) for s in ref["scenes"]}
    save(root/"目录召回.json",pages)
    def valid(z):
        return [s["id"] for s in z["scenes"]]==list(pages) and all(isinstance(s["ranked"],list) and len(set(s["ranked"]))==len(s["ranked"])<=2 and set(s["ranked"])<=pages[s["id"]].keys() for s in z["scenes"])
    shortlist=checked_json(g,"text-scenes",CHOICE+compact({"reference":ref,"source_scenes":pages}),valid,limit=1250,attempts=2)
    save(root/"粗选.json",shortlist)
    menus={}
    choices={}
    for item in shortlist["scenes"]:
        sid=item["id"]
        menus[sid]={k:[[w,cat.windows[w]["action"],cat.windows[w]["speech"]] for w in cat.groups[k]] for k in item["ranked"]}
        choices[sid]={w for k in item["ranked"] for w in cat.groups[k]}
    def bounds(row):
        first,last=row["first"],row["last"]
        if first not in choices[row["id"]] or last not in choices[row["id"]] or first.split(":")[0]!=last.split(":")[0]:
            raise ValueError("原窗不属于该场候选")
        return cat.bounds(first,last)
    def binding(z):
        if [s["id"] for s in z["scenes"]]!=list(pages) or not z["gag_bridge"]:return False
        cast={}; inverse={}
        for row,s in zip(z["scenes"],ref["scenes"],strict=True):
            if row.get("gap"):continue
            bounds(row)
            if set(row["cast"])!=set(s["roles"]):return False
            for r,actor in row["cast"].items():
                if not actor or cast.setdefault(r,actor)!=actor or inverse.setdefault(actor,r)!=r:
                    raise ValueError("人物绑定发生变化或多人共用同一身份")
        return True
    frozen=checked_json(g,"text-window",DETAIL+" 每段最长36秒。同一场号的窗口按原片时间顺序列出。"+compact({"reference":ref,"ranking":shortlist,"original_windows":menus}),binding,limit=1400,attempts=2)
    save(root/"文字选材冻结.json",frozen)
    exports=[]
    for idx,row in enumerate(frozen["scenes"]):
        if row.get("gap"):continue
        source,signature,a,b=bounds(row)
        media=extract(root,source,a,b,f"第{idx+1}场_连续原片",False)
        exports.append({"scene":row["id"],"first":row["first"],"last":row["last"],"source":source,"source_sha":signature,"start":a,"end":b,"file":media.name,"sha256":sha(media)})
    save(root/"交付原片.json",exports)

if __name__=="__main__":
    output=Path(sys.argv[1])
    output.mkdir(exist_ok=True,parents=True)
    began=output/"启动时间.json"
    if not began.exists():save(began,{"epoch":time.time()})
    reference=read_reference(output,Path(sys.argv[2]))
    pick(output,Catalog(read(Path(os.environ["VIDEO_CATALOG"]))),reference)
    save(output/"选材完成时间.json",{"epoch":time.time()})
