"""Project GLM's reference onto a basic brief and preserve source evidence by actor."""
from pathlib import Path
import json,sys,time
from adaptation_reference import source_record
from model_request import Gateway
from action_io import checked_json
from media_tools import read,save
def prepare(root):
    d=root/'source-read'
    if not (d/'output.json').is_file():
        replies=sorted((d/'ledger').glob('read*/response.json'),key=lambda p:p.stat().st_mtime)
        raw=json.loads(read(replies[-1])['response']['choices'][0]['message']['content'])
        save(d/'output.json',source_record(raw))
        save(d/'time.json',{'start':min(p.stat().st_mtime for p in (d/'ledger').glob('*/request.json')),'end':max(p.stat().st_mtime for p in (d/'ledger').glob('*/rejected.json'))})
    d=root/'basic-read';g=Gateway(d);g.set_budget('read',3,100000);t=time.time()
    if (d/'output.json').is_file():return
    prompt="""独立查看附件。为一位拿其他素材改编的剪辑师写基础场景资料。只输出 JSON：places 是地理位置/叙事时空列表（换近景、换发言者不算换场），people 是人物身份字符串列表，format 是对白/独白/旁白等，opening 是一句交代最初双方在做什么的普通话，turn_taking 是说话者顺序/同一人是否留场，用人物名或代号。请将包袱、人物最终态度、关键原话、转折和收尾留给单独的表，本次表中不写。"""
    v=checked_json(g,'read',prompt,lambda x:all(x.get(k) for k in ['places','people','format','opening','turn_taking']),[root/'reference.mp4'],limit=950)
    save(d/'output.json',v);save(d/'time.json',{'start':t,'end':time.time()})
if __name__=='__main__':prepare(Path(sys.argv[1]))
