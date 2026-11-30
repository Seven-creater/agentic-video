"""Freeze both dialogue cuts before sending independent, appearance-only attribution questions."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import random
import sys
from media_tools import audio_hash, inspect, read, save, sha
from model_request import Gateway
from experiment import observation


def freeze(root):
    clock=read(root/'input'/'clock.json')
    arms=[]
    for name in ['G11-before','G11-after']:
        folder=root/'runs'/name
        final=read(folder/'final.json')
        if name=='G11-after' and 'review_checked' not in final:
            raise RuntimeError('Dialogue receipt recovery has not closed')
        version=final['final_version']
        if version < 0:
            raise RuntimeError(f'{name} ended without a cut')
        film=folder/f'v{version}'/'film.mp4'
        edit=read(film.parent/'edit.json')
        assert sha(film)==edit['sha256']
        assert audio_hash(film)==clock['audio_sha256']
        assert int(next(s for s in inspect(film) if s['codec_type']=='video')['nb_frames'])==clock['total_frames']
        arms.append({'name':name,'film':str(film),'sha256':sha(film),'version':version,'audio':clock['audio_sha256']})
    manifest=root/'frozen.json'
    if manifest.exists():
        assert read(manifest)==arms
    else:
        save(manifest,arms)
    return arms


def judge(root):
    arms=freeze(root)
    lines=read(root/'input'/'clock.json')['lines']
    jobs=[(arm,i,line['out']) for arm in arms for i,line in enumerate(lines,1)]
    random.Random(689213).shuffle(jobs)
    numbered=[{'key':f'blind-{n:03}','arm':arm['name'],'line':i,'out':out,'media':arm['film'],'sha256':arm['sha256']} for n,(arm,i,out) in enumerate(jobs,1)]
    save(root/'blind-key.json',numbered)
    gateway=Gateway(root)
    def one(j):
        file=Path(j['media'])
        assert sha(file)==j['sha256']
        lo,hi=j['out']
        prompt=(f'请独立看这条匿名带声短片。只判断从 {lo/30:.3f} 秒到 {hi/30:.3f} 秒听到的那一句。'
                '可以连看前后的交流。在这句的时间内，观众会认为哪位画面人物在发声？用外观或衣着唯一描述此人。'
                '如果有多人，请区分发声者与被拍到但没在说的人。确实分不清就写“不确定”；只凭声音或剧情推测请明确。'
                '返回简短 JSON，字段为 heard（实际听到的话，听不清可写未知），speaker（最可能的发言者外观或不确定），'
                'basis（该时刻画面给出的线索，说明是直接观察或推测），visibility（在画内、画外或不清楚）。')
        ans=gateway.call(j['key'],'qwen',prompt,media=[file],limit=700)
        save(root/'judgments'/(j['key']+'.json'),observation(ans))
    with ThreadPoolExecutor(3) as ex:
        list(ex.map(one,numbered))


if __name__=='__main__':
    judge(Path(sys.argv[1]))
