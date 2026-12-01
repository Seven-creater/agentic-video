"""Search full source descriptions, inspect continuous originals and transfer source-only observations."""
import argparse
import json
from collections import Counter, defaultdict
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

from action_io import checked_json, compact, fn, native_action, run_lock, UnresolvedDraft
from media_tools import ff, inspect, read, save, sha
from model_request import Gateway
from request_budget import BudgetExceeded


def terms(text):
    return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", text)) | set(re.findall(r"[A-Za-z0-9_]+", text.lower()))


class Catalog:
    def __init__(self, data):
        self.windows = data["windows"]
        self.scenes = data["scenes"]
        self.groups = defaultdict(list)
        self.text = {}
        for k, w in self.windows.items():
            self.groups[k.split(":")[0]].append(k)
            self.text[k] = " ".join((w["action"], w["speech"], " ".join(w["people"])))
        self.tokens = {k: terms(t) for k, t in self.text.items()}
        counts = Counter(t for ts in self.tokens.values() for t in ts)
        self.weight = {t: math.log1p(len(self.windows) / (1+n)) for t,n in counts.items()}
        for keys in self.groups.values():
            keys.sort(key=lambda k: (self.windows[k]["start"], self.windows[k]["end"], k))

    def rows(self, keys):
        return [{"id": k, "at": [self.windows[k]["start"], self.windows[k]["end"]],
                 "picture": self.windows[k]["action"], "speech": self.windows[k]["speech"]} for k in keys]

    def search(self, cues, offset):
        words = terms(" ".join(cues))
        ranked = []
        for scene, keys in self.groups.items():
            scores = [sum(self.weight[t] for t in sorted(words & self.tokens[k])) for k in keys]
            # Rank scenes by their best adjoining windows; show the actual text, including adjacent evidence.
            def local_score(i):
                return scores[i] + 0.35 * sum(scores[max(0,i-1):i] + scores[i+1:i+2])
            best = max(range(len(keys)), key=local_score)
            if local_score(best):
                ranked.append((-local_score(best),scene,best))
        ranked.sort()
        hits=[]
        for _, scene, i in ranked[offset:offset+7]:
            keys=self.groups[scene]
            hits.append({"scene":scene,"anchor":keys[i],"neighbors":self.rows(keys[max(0,i-1):i+2])})
        return {"matches":len(ranked),"offset":offset,"hits":hits}

    def bounds(self, first, last):
        if first not in self.windows or last not in self.windows:
            raise ValueError("窗口不存在，用搜索或目录返回的原窗口号")
        x,y=self.windows[first],self.windows[last]
        if x["source"] != y["source"] or x["start"] > y["start"] or not 0 < y["end"]-x["start"] <= 36.01:
            raise ValueError("起止必须顺序一致、同源，连续预览至多36秒；缩短或分两次看")
        return x["source"],x["source_sha"],x["start"],y["end"]


def extract(folder, source, a, b, basename, preview):
    """One continuous extract with original playback speed. Viewing proxies omit the source soundtrack."""
    path=folder/(basename+".mp4")
    if path.exists():
        return path
    tmp=folder/(basename+".part.mp4")
    argv=["ffmpeg","-nostdin","-loglevel","error","-ss",f"{a:.3f}","-i",source,"-t",f"{b-a:.3f}","-map","0:v:0"]
    if preview:
        argv+=["-an","-vf","fps=8,scale=640:-2"]
    else:
        argv+=["-map","0:a:0?","-c:a","aac","-b:a","160k"]
    argv+=["-c:v","libx264","-preset","veryfast","-crf","19","-threads","2","-f","mp4","-movflags","frag_keyframe+empty_moov","pipe:1"]
    with tmp.open("wb") as output:
        subprocess.run([os.environ["MONTAGE_SSH"],shlex.join(argv)],stdout=output,check=True,timeout=180)
    # Remux so native players report duration and support seeking.
    fixed=folder/(basename+".ready.mp4")
    ff("-i",tmp,"-map","0","-c","copy","-movflags","+faststart",fixed)
    v=next(s for s in inspect(fixed) if s["codec_type"]=="video")
    if abs(float(v["duration"])-(b-a))>0.18:
        raise ValueError(f"连续摘录时长不符 {v['duration']} vs {b-a}")
    fixed.replace(path)
    tmp.unlink()
    return path


STRING={"type":"string","minLength":1}
INT={"type":"integer","minimum":0}
NUM={"type":"number","minimum":0}
LIMITS={"steps":14,"calls":34,"tokens":240000}
OBS="只观察附件中的连续无声源画面，供未来未知任务查询。不猜原台词，不编人物名。用中文 JSON 回答 {place,actors,interaction,limits,events:[{a,b,seen}]}，前四项是简短字符串，后项是按附件相对秒标记的可见动作、同框、听说/换镜和疑点，覆盖变化。辨不出开口或朝向请明确。"
BRIEF="你是单一 GLM 选材师。这是一部用动画素材另配参考原声的新作品。R1/R2等仅是同一个参考内部的角色序号；请自己挑任何适合的动画外观承接其对话。为本参考找能在后期用原配音剪成故事的一组源画面。看整场是否站得住，同一对人的对话关系优先；原话、衣着、情绪可替换。可保留同框长镜或复用自然的对白近景。按需要搜索全库、翻页、查看相邻窗口或连续原片，自主决定何时够剪。有够用的组合即交接或如实报缺。真实可用时长含自然可复用的区段，不要求时长等同参考。画面合适更重要。观察卡仅是以前的源画面观察，可能不适合当前任务。窗口目录的文字也可能不准，结合连续画面独立判断。只应提交本轮看过的源片，用附件相对秒选可用范围，未提交的片段不会出现在交付里。一次一个工具。"


def tools_for(watched):
    tools=[fn("search_groups","全库所有窗口按查询词与相邻连续窗检索，每页7组，可更换短查询词。",{"cues":{"type":"array","items":STRING,"minItems":1},"offset":INT}),
           fn("browse_catalog","按目录分页浏览所有场，包括词面未命中的场，每页30场。",{"offset":INT}),
           fn("scene_windows","看某素材场的全部窗口和相邻场号。",{"scene":STRING}),
           fn("watch_source","从第一个窗口开头连续看到最后一个窗口结尾，含中间所有原帧时间；同号可只看一窗。",{"first":STRING,"last":STRING}),
           fn("report_gap","现有证据或预算不足以提交，记录缺口。",{"reason":STRING})]
    if watched:
        props={"seen":{"type":"string","enum":list(watched)},"a":NUM,"b":NUM,"use":STRING}
        item={"type":"object","properties":props,"required":list(props),"additionalProperties":False}
        tools.append(fn("submit_pool","自主停止，逐项列要交付的源片片段。a/b为本轮所看附件内的相对秒。",{"picks":{"type":"array","minItems":1,"items":item},"reason":STRING,"limits":STRING}))
    return tools


def observe(gw,key,path,duration):
    def valid(v):
        if not isinstance(v,dict) or not all(isinstance(v.get(k),str) and v[k].strip() for k in ("place","actors","interaction","limits")):return False
        return bool(v.get("events")) and all(isinstance(e,dict) and all(type(e.get(k)) in (int,float) for k in ("a","b")) and 0<=e["a"]<e["b"]<=duration+.04 and isinstance(e.get("seen"),str) and e["seen"].strip() for e in v["events"])
    return checked_json(gw,key,OBS+f" 时长 {duration:.2f} 秒。",valid,[path],limit=1650,attempts=2)


def frozen_source_memory(folder, state):
    """Publish verified observations after stop. Whole-clip facts can survive a malformed event table."""
    contract = state["contract"]
    if not state.get("end"):
        raise ValueError("源观察要在选材冻结后发布")
    attempted = defaultdict(list)
    for i, event in enumerate(state["events"]):
        if event["tool"] == "watch_source" and event["result"].get("seen"):
            attempted[event["result"]["seen"]].append(i)
    cards = []
    for key, view in state["watched"].items():
        card = {k: view[k] for k in ("windows", "source_sha", "absolute", "duration")}
        if "observation_error" not in view["facts"]:
            cards.append(dict(card, facts=view["facts"]))
            continue
        fingerprint = sha(folder / view["clip"]) + ".mp4"
        for i in attempted[key]:
            recovered = False
            for path in sorted((folder / "ledger").glob(f"pool-observe-{i}*/response.json")):
                if not (path.parent.name == f"pool-observe-{i}" or path.parent.name.startswith(f"pool-observe-{i}-fix")):
                    continue
                req = read(path.with_name("request.json"))
                if (req["media"] != [fingerprint] or req.get("history") or req.get("tools")
                        or not req["prompt"].startswith(OBS)):
                    continue
                choices = read(path)["response"].get("choices", [])
                if not choices or choices[0].get("finish_reason") != "stop":
                    continue
                try:
                    reply = json.loads(choices[0]["message"].get("content") or "")
                except (TypeError, ValueError):
                    continue
                names = ("place", "actors", "interaction", "limits")
                if not isinstance(reply, dict) or not all(isinstance(reply.get(k), str) and reply[k].strip() for k in names):
                    continue
                summary = {k: reply[k] for k in names}
                summary["evidence_scope"] = "整段观察；事件时间表未通过校验，具体可用部分须回看。"
                cards.append(dict(card, facts=summary))
                recovered = True
                break
            if recovered:
                break
    return {"catalog_sha": contract["catalog"], "reference_sha": contract["reference"], "facts": cards}


def dialogue_shape(ref):
    """Preserve the relationship graph and turn clock; source casting is open for this diagnostic."""
    people = {}
    def role(original):
        if not original or original == "?":
            return "?"
        if original not in people:
            people[original] = f"R{len(people)+1}"
        return people[original]
    scenes = [{"id": s["id"], "source_seconds": [s["a"], s["b"]],
               "mode": s.get("mode"), "participants": [role(x) for x in s["people"]]}
              for s in ref["scenes"]]
    turns = [{"scene": t.get("scene"), "speaker": role(t.get("speaker")),
              "listener": role(t.get("listener")), "out": [t.get("a"), t.get("b")]}
             for t in ref.get("turns", [])]
    return {"scenes": scenes, "turns": turns}


def run(folder, catalog_path, reference, memory=None):
    folder.mkdir(parents=True,exist_ok=True)
    cat=Catalog(read(catalog_path))
    catalog_sha=sha(catalog_path)
    ref=read(reference)["record"]
    target=dialogue_shape(ref)
    with run_lock(folder):
        start=time.time()
        cards=read(memory) if memory else {}
        if cards and (cards["catalog_sha"]!=catalog_sha or cards["reference_sha"]==sha(reference)):
            raise ValueError("经验来源与测试输入不兼容")
        contract={"catalog":catalog_sha,"reference":sha(reference),"handoff":"dialogue-shape-v1","memory":sha(memory) if memory else None,"limits":LIMITS}
        path=folder/"state.json"
        state=read(path) if path.exists() else {"contract":contract,"start":start,"events":[],"watched":{},"end":None}
        if state["contract"]!=contract:raise ValueError("输入已变更")
        save(path,state)
        gw=Gateway(folder); gw.set_budget("pool-",LIMITS["calls"],LIMITS["tokens"])
        while not state["end"] and len(state["events"])<LIMITS["steps"]:
            i=len(state["events"]); seen=state["watched"]; latest=state["events"][-1] if i else {}
            prompt=BRIEF+compact({"参考":target,"全库":{"场":len(cat.scenes),"原窗":len(cat.windows)},"剩余决策步":LIMITS["steps"]-i,
                "可调阅的跨片源事实":cards.get("facts",[]),"当前已看":{k:{"bounds":v["windows"],"duration":v["duration"],"facts":v["facts"]} for k,v in seen.items()},
                "动作历史":[[e["tool"],e.get("args")] for e in state["events"]],"最近回执":[e["result"] for e in state["events"][-2:]]})
            media=[folder/latest["result"]["clip"]] if latest.get("tool")=="watch_source" and "clip" in latest["result"] else []
            def verify(name,args):
                if name=="watch_source":
                    cat.bounds(args["first"],args["last"])
                if name=="scene_windows" and args["scene"] not in cat.groups:raise ValueError("场号不在目录")
                if name=="submit_pool":
                    for p in args["picks"]:
                        if not 0<=p["a"]<p["b"]<=seen[p["seen"]]["duration"]+.001:
                            raise ValueError("所选起止越出相应附件的时长")
            tag=f"pool-step-{i:02d}"
            try:
                name,args,msg=native_action(gw,tag,prompt,tools_for(seen),verify,media,limit=2300,attempts=2)
                if name=="search_groups": result=cat.search(args["cues"],args["offset"])
                elif name=="browse_catalog":
                    ids=list(sorted(cat.scenes))[args["offset"]:args["offset"]+30]
                    result={k:cat.scenes[k][1] for k in ids}
                elif name=="scene_windows":
                    k=args["scene"]; ids=sorted(cat.groups); n=ids.index(k)
                    result={"scene":k,"nearby":ids[max(n-1,0):n]+ids[n+1:n+2],"windows":cat.rows(cat.groups[k])}
                elif name=="watch_source":
                    first,last=args["first"],args["last"]
                    source,source_sha,a,b=cat.bounds(first,last); ident=first+"~"+last
                    if ident not in seen:
                        clip=extract(folder,source,a,b,"view-"+ident.replace(":","_"),True)
                        try:
                            facts=observe(gw,"pool-observe-"+str(i),clip,b-a)
                        except ValueError as exc:
                            facts={"observation_error":str(exc)[:220],"note":"源事实未通过格式校验，仍可根据连续预览自行判断。"}
                        seen[ident]={"windows":[first,last],"source":source,"source_sha":source_sha,"absolute":[a,b],"duration":round(b-a,3),"clip":clip.name,"facts":facts}
                    result={"seen":ident,"clip":seen[ident]["clip"],"duration":seen[ident]["duration"],"source_notes":seen[ident]["facts"]}
                else:
                    result={"status":"submitted" if name=="submit_pool" else "gap",**args}
                    state["end"]=result
                event={"tool":name,"args":args,"result":result,"call_id":msg["tool_calls"][0]["id"]}
            except UnresolvedDraft as exc:
                event={"tool":"rejected","result":exc.receipt}
            except BudgetExceeded as exc:
                state["end"]={"status":"budget","reason":str(exc)}
                save(path,state);break
            state["events"].append(event);save(path,state)
        if not state["end"]:state["end"]={"status":"steps","reason":"达到共同的最大步数"}
        state.setdefault("stopped_at",time.time());save(path,state)
        save(folder/"source-memory.json",frozen_source_memory(folder,state))
        for j,pick in enumerate(state["end"].get("picks",[]),1):
            record=state["watched"][pick["seen"]];a=record["absolute"][0]
            extract(folder,record["source"],a+pick["a"],a+pick["b"],f"原片{j:02d}",False)
        return state


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    for key in ("folder","catalog","reference"):parser.add_argument(key,type=Path)
    parser.add_argument("--memory",type=Path)
    cli=parser.parse_args()
    if cli.reference.suffix.lower()==".mp4":
        if cli.memory:
            parser.error("连续对话核验使用原片观察，当前入口不能载入旧版素材记忆")
        from reference_scene_needs import needs
        from adapt_scene_brief import project
        from full_scene_read import run as read_library
        from audition_dialogue import run as audition
        from compare_source_evidence import run as compare
        with run_lock(cli.folder):
            contract_path=cli.folder/"dialogue-proof-inputs.json"
            inputs={"catalog_sha":sha(cli.catalog),"reference_sha":sha(cli.reference)}
            if contract_path.exists() and read(contract_path)!=inputs:
                raise ValueError("目录或参考已改变，请使用独立运行目录")
            save(contract_path,inputs)
            cat=Catalog(read(cli.catalog))
            if not (cli.folder/"reference.json").is_file():needs(cli.folder,cli.reference)
            if not (cli.folder/"reference-transfer.json").is_file():project(cli.folder)
            if not (cli.folder/"full-catalog-read.json").is_file():read_library(cli.folder,cat)
            audition(cli.folder,cat)
            if not (cli.folder/"最终源片核对.json").is_file():compare(cli.folder)
    else:
        run(cli.folder,cli.catalog,cli.reference,cli.memory)
