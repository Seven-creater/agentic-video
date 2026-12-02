"""Compare earlier and later candidates together; verify one continuous, unmixed interval."""
from pathlib import Path
import sys
from action_io import checked_json,compact
from media_tools import ff,read,save
from model_request import Gateway

def run(root):
    g=Gateway(root);g.set_budget('final-',5,80000)
    first=read(root/'selection.json')['seen'] if (root/'selection.json').is_file() else []
    wide=root/'全目录试听';second=read(wide/'state.json')['seen']
    candidates={c['id']:(c,parent) for batch,parent in [(first,root),(second,wide)] for c in batch}
    r=read(root/'reference.json')
    evidence={wid:{k:c['observed'][k] for k in ('place','pair','turns','limits')} for wid,(c,_) in candidates.items()}
    prompt="""只在已实看的候选内，挑一段最说明问题的连续片给观众看。判断场景功能是否对应、同一对演员的主次和对向交流是否看得清、两人是否先后确实对彼此发言。服色表情称谓和具体发言内容可重新创作。动画只要能演出这些关系即可。原参考人物、场地及对话观察："""+compact({k:r[k] for k in ['scenes','roles','exchange']})+"。下列是对同一批实帧的观察，可以不相信里面缺乏证据的归属。只选有实际信息的一小段，保留两人及其说和接的机会，避免一段跨片头/地点/演员切换。若均不够，挑最有说明力的一段并明确哪项不足。输出 JSON {id,a,b,scene,actors,dialogue,qualified,reason}，秒为相对秒。qualified 为布尔值。"+compact(evidence)
    def verified(v):
        tup=candidates.get(v.get('id'))
        return tup and type(v.get('qualified')) is bool and all(v.get(k) for k in ('scene','actors','dialogue','reason')) and isinstance(v.get('a'),(float,int)) and isinstance(v.get('b'),(float,int)) and 0<=v['a']<v['b']<=tup[0]['end']-tup[0]['start']+.04
    dec=checked_json(g,'final-pick',prompt,verified,limit=1500)
    d,folder=candidates[dec['id']];file=root/'复核用连续原片.mp4'
    ff('-ss',dec['a'],'-i',folder/d['raw'],'-t',dec['b']-dec['a'],'-map','0:v','-map','0:a:0','-c:v','libx264','-preset','veryfast','-crf','17','-c:a','aac','-b:a','144k','-movflags','+faststart',file)
    proxy=root/'final-view.mp4';ff('-i',file,'-vf','scale=768:-2,fps=20','-c:v','libx264','-c:a','aac',proxy)
    q="""你不知道参考和别人的选片理由。观看这个带原音的连续片段，复述真实时序。只填写看得清或听得出的事实，不用片名、配音想象和角色常识。谁先和谁交流、对方是主动开口说话还是听、点头或叫一声？每位各给一个可单独检查的时间和依据。场景、角色关系能确认到什么程度？有标题、换场或第三个主体就注明。JSON {place,actors,beats,two_way(yes/no/uncertain),limitations}。"""
    check=checked_json(g,'final-view',q,lambda v:v.get('two_way') in ('yes','no','uncertain') and v.get('beats') is not None,[proxy],limit=2200)
    save(root/'最终源片核对.json',{'selection':dec,'blind_observation':check,'absolute_seconds':[d['start']+dec['a'],d['start']+dec['b']],'movie':file.name})
if __name__=='__main__':run(Path(sys.argv[1]))
