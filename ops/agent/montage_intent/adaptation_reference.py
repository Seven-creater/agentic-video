"""Read a previously unseen reference and the independent source in isolated GLM calls."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys, time, json
from action_io import checked_json
from model_request import Gateway
from media_tools import save

REFERENCE = """你第一次看到此参考短片。看完整段，仅据能看到或听到的证据。为使用另一组画面重写对白的剪辑师交接。输出一个 JSON 对象，有且只有两个顶层字段。
common 是基础交接，给 scenes(场数整数)、format(对白/独白/旁白等)、roles(角色身份字符串数组)、opening(一句话中性描述开场处境，仅写转折发生以前的常规处境，不含包袱/原话/评语/后续)、continuity(跨场人物延续与说话关系)。不必复述原台词。
recognition 是对这个参考有辨识度的梗的独立判断，给 setup(观众先以为什么)、turn(哪一下令理解改变)、payoff(末尾的意思及与前面关系)、evidence(原片里支持这种读法的可定位时刻、画面或可辨台词)、adaptable(换人换场改词时什么能变、什么必须传达)、uncertainty(看不准的地方)。区分能确认与猜测，不以片名或记忆补齐。"""
SOURCE = """这是唯一可用的无声原素材。看完连续画面及带源帧编号的索引。制作普通话双人对话要用。请自由识别谁是谁、同框位置和反打、哪段嘴有动、哪段是一次性的明显动作。输出 JSON，cast 两个条目，每条有 id(P1或P2)、appearance、voice(从声线 M、F 各选一个，整个项目绑定同一个演员)、evidence。windows 为实看得到的源帧范围(30fps，0起，结束不含)、人物、开口或动作、可用性及不确定性。仅观察画面，不写故事或对白。"""
def source_record(value):
    cast=value['cast']
    if sorted(c['id'] for c in cast)!=['P1','P2'] or sorted(c['voice'] for c in cast)!=['F','M']:
        raise ValueError('需两名不同演员和两条不同声线')
    windows=value.get('windows') or [w for c in cast for w in c.get('windows',[])]
    if not windows or any(not 0<=w['start']<w['end']<=489 for w in windows):
        raise ValueError('源窗需给出有效的 start 和 end 帧')
    return {'cast':[{k:v for k,v in c.items() if k!='windows'} for c in cast], 'windows':windows}

def run(root,kind,prompt,files,keys):
    d=root/kind; g=Gateway(d); g.set_budget('read',4,120000)
    if (d/'output.json').is_file():return
    t=time.time()
    def check(x):
        if kind=='source-read':
            return bool(source_record(x))
        return all(k in x and x[k] for k in keys)
    value=checked_json(g,'read',prompt,check,files,limit=2400)
    if kind=='reference-read':
        assert all(k in value['common'] for k in ('scenes','format','roles','opening','continuity'))
    else:
        value=source_record(value)
    save(d/'output.json',value); save(d/'time.json',{'start':t,'end':time.time()})
if __name__=='__main__':
    root=Path(sys.argv[1]).resolve()
    with ThreadPoolExecutor(2) as ex:
        a=ex.submit(run,root,'reference-read',REFERENCE,[root/'reference.mp4'],['common','recognition'])
        b=ex.submit(run,root,'source-read',SOURCE,[root/'source.mp4',root/'index.jpg'],['cast','windows'])
        a.result(); b.result()
