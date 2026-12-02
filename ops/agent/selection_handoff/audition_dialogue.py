"""Compare independent source witnesses with the reference, preserving all rejected reels."""
import sys,os,time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from action_io import compact,checked_json
from media_tools import ff,read,save,inspect
from model_request import Gateway
from reciprocal_selection import watch
from source_pool_search import Catalog
from full_scene_read import project

def run(folder,cat):
    root=folder/'全目录试听';root.mkdir(exist_ok=True); g=Gateway(root);g.set_budget('sel-',30,350000)
    source=read(folder/'reference-transfer.json');ref=project(source)
    pages=read(folder/'full-catalog-read.json')
    ids=list(dict.fromkeys(w for page in pages for w in page['choice']))
    old=read(folder/'selection.json')['seen'] if (folder/'selection.json').is_file() else []
    brief={w:{'place':cat.scenes[w.split(':')[0]][1].split('|内容')[0][:148],'around':cat.rows(cat.groups[w.split(':')[0]][max(0,cat.groups[w.split(':')[0]].index(w)-1):cat.groups[w.split(':')[0]].index(w)+2])} for w in ids}
    state=root/'state.json';s=read(state) if state.exists() else {'seen':[],'rounds':[],'result':None,'start':time.time()}
    if s['result']:return
    byid={c['id']:c for c in s['seen']}
    for i in range(len(s['rounds'])+1,3):
        if s['result']:return
        remaining=[w for w in ids if w not in byid and w not in {c['id'] for c in old}]
        p="""全库449场的全部页均已阅读，以下是各页的初提原窗。选出最值得看连续原片的三个不同窗口，优先可能真正相互发话的两位角色，尽量是与参考相近的室内谈话空间、位置或互动能显示一方主导另一方作答。在场地和双方开口之间留意短板，不能靠一个好方面抵消另一个。可让动画的不同外观、称谓、服饰或原谈话话题承接功能。不要凭想象填写不存在的互答。返回 JSON {"watch":["窗号"],"why":"一句理由"}。参考事实："""+compact(ref)+'\n已发现缺口：'+compact([w['reason'] for w in s['rounds']])+'\n候选：'+compact({w:brief[w] for w in remaining})
        def valid(v):
            ws=v.get('watch',[]);return 1<=len(ws)<=3 and all(w in remaining for w in ws) and len({w.split(':')[0] for w in ws})==len(ws)
        noms=checked_json(g,f'sel-shortlist-{i}',p,valid,limit=1300)
        with ThreadPoolExecutor(3) as pool:
            cs=[f.result() for f in [pool.submit(watch,root,cat,g,i,w,2800) for w in noms['watch']]]
        s['seen'].extend(cs);byid.update({c['id']:c for c in cs})
        eligible=[c['id'] for c in s['seen'] if c['observed']['exchange'].lower()=='yes' and len({str(t['who']) for t in c['observed']['turns']})>=2]
        p="""你已收到源片连续观察。判断是否有合适的一段独立空间里的双人真实对话，可演参考中的人物关系。时间必须是两人连续交流的原视频相对秒，不能用窗外或别场的回答。请核对 who 和 sign 说的是不是同一个角色，若写的是另一人开口或只是笑、点头、吃、叫、路过，则不能当作这一人讲话。源对白实际主题不必对应参考；衣服颜色、贵族身份、特定表情都不是门槛。区分三项是否吻合，任选任何有证据的拍法。如无三项均可成立的候选，写 closest 和 gap，保留最好可看片供用户判断。不要按目标反推画面事实。输出 JSON 对象，action 取 candidate 或 gap，id 候选窗完整编号，a,b 最值得核验的原片相对起止秒，scene,actors,dialogue,reason 各一句列出源片依据、差距。参考："""+compact(ref)+'\n最低有两个说者的记录：'+compact(eligible)+'\n观察：'+compact([{'id':c['id'],'source':c['observed']} for c in s['seen']])
        def decide(v):
            w=v.get('id');a=v.get('a');b=v.get('b')
            if w not in byid or not isinstance(a,(float,int)) or not isinstance(b,(float,int)) or not 0<=a<b<=byid[w]['end']-byid[w]['start']+.04 or not all(v.get(k) for k in ('scene','actors','dialogue','reason')):return False
            if v.get('action')=='gap':return True
            if v.get('action')!='candidate' or w not in eligible:return False
            return len({str(t['who']) for t in byid[w]['observed']['turns'] if max(a,t['a'])+.18<min(b,t['b'])})>=2
        dec=checked_json(g,f'sel-compare-{i}',p,decide,limit=1700)
        c=byid[dec['id']]; f=root/f'连续候选{i}.mp4'
        ff('-ss',dec['a'],'-i',root/c['raw'],'-t',dec['b']-dec['a'],'-map','0:v:0','-map','0:a:0','-c:v','libx264','-crf','17','-preset','veryfast','-c:a','aac','-b:a','144k','-movflags','+faststart',f)
        proxy=root/f'check-{i}.mp4';ff('-i',f,'-vf','scale=768:-2,fps=20','-c:v','libx264','-crf','20','-preset','veryfast','-c:a','aac','-b:a','96k',proxy)
        audit=checked_json(g,f'sel-check-{i}',"""自由复述这段原片。只看这个附件，你没有文字答案。能否确认双方先后都向对方说了话？一句一句区分真的发言、无语言的叫声、吃喝、表情反应或第三人的声音；可辨时举出字幕/听到的字，但字幕本身不足以判定发言者。写相对时间。两个人各是什么样、什么位置关系，在什么空间？场地或声音归属前后有无切换？输出 JSON，place,people,story 各一两句、two_way 仅填 yes/no/uncertain、turns 数组（每项谁、何时、什么动态证据）、limits。没有充分证据请明说。""",lambda v:v.get('two_way') in ('yes','no','uncertain') and isinstance(v.get('turns'),list),[proxy],limit=2200)
        dec['nomination']=noms;dec['audit']=audit;dec['movie']=str(f);s['rounds'].append(dec)
        if (dec['action']=='candidate' and audit['two_way']=='yes') or i==2:s['result']=dec;s['end']=time.time()
        save(state,s)
        if s['result']:return
if __name__=='__main__':run(Path(sys.argv[1]),Catalog(read(Path(os.environ['VIDEO_CATALOG']))))
