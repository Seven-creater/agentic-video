"""Continue a recorded dialogue decision with independently switchable evidence and viewing."""
import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import re
import shutil

from dialogue_loop import Dialogue
from experiment import execute, fn, integer, string
from media_tools import FPS, ff, inspect, read, save, sha
from model_request import Gateway


WATCH_CURRENT = fn('watch_current', '只读复看当前成片的指定区间，带实际配音。left 含、right 不含，均为成片帧号。无需先改镜头。',
                   {'version': integer, 'left': integer, 'right': integer, 'question': string})

ARM_SWITCHES = {
    'base': (False, False),
    'coordinates': (True, False),
    'view': (False, True),
    'both': (True, True),
}


def source_ranges(events):
    records = []
    for event in events:
        if event.get('tool') != 'inspect_source':
            continue
        result = event.get('result', {})
        observed = result.get('observation')
        if result.get('status') != 'ok' or not isinstance(observed, dict):
            continue
        args = event['args']
        for label in observed:
            match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*[_～~–-]\s*(\d+(?:\.\d+)?)', label)
            if not match:
                continue
            first, last = (Fraction(s) * FPS for s in match.groups())
            left = args['start'] + int(first)
            right = min(args['end'], args['start'] + math.ceil(last))
            if first < last and left < right:
                records.append({'观察轮':event['turn'], '观察条目':label,
                                'source':args['source'], '源帧左闭右开':[left,right]})
    return records


@dataclass
class Replay:
    seed: Path
    parent: Path
    coordinates: bool
    allow_view: bool
    decision_limit: int = 4
    watch_limit: int = 3
    token_limit: int = 45000

    def restore(self, directory):
        context = read(self.seed)
        parent = read(self.parent/'edit.json')
        if parent['version'] != 0 or parent['cuts'] != context['时间轴'] or sha(self.parent/'film.mp4') != parent['sha256']:
            raise ValueError('回放请求与首剪成片不一致')
        dest = directory/'v0'
        dest.mkdir(exist_ok=True)
        for name in ('edit.json','film.mp4','preview.mp4'):
            shutil.copyfile(self.parent/name, dest/name)
        return context['历史'], parent

    def prepare_turn(self, state, tools, version):
        state['当前版本'] = version
        if self.coordinates:
            state['查源观察坐标'] = source_ranges(state['历史'])
        if self.allow_view and state['剩余看片'] > 0:
            tools.append(WATCH_CURRENT)

    def window(self, directory, versions, args, turn, total):
        version, left, right = (args[key] for key in ('version','left','right'))
        if type(version) is not int or version != len(versions)-1:
            raise ValueError('请使用当前成片版本')
        if type(left) is not int or type(right) is not int or not 0 <= left < right <= total:
            raise ValueError('请给出成片界内左闭右开的帧区间')
        if not isinstance(args['question'],str) or not args['question'].strip():
            raise ValueError('请说明希望观察什么')
        film = directory/f'v{version}'/'film.mp4'
        rate = int(next(s['sample_rate'] for s in inspect(film) if s['codec_type']=='audio'))
        ratio = Fraction(rate,FPS)
        audio_start,audio_end = round(left*ratio), round(right*ratio)
        view = directory/f'current{turn}.mp4'
        ff('-i',film,'-vf',f'trim=start_frame={left}:end_frame={right},setpts=PTS-STARTPTS,scale=640:360',
           '-af',f'atrim=start_sample={audio_start}:end_sample={audio_end},asetpts=PTS-STARTPTS',
           '-c:a','aac','-c:v','libx264','-preset','veryfast','-threads',2,view)
        streams = inspect(view)
        if int(next(s['nb_frames'] for s in streams if s['codec_type']=='video')) != right-left or not any(s['codec_type']=='audio' for s in streams):
            raise ValueError('复看片段缺少音轨或长度不符')
        question = (f'这是第{version}版实际带声成片的局部窗口。成片每秒{FPS}帧，原片第[{left},{right})帧'
                    f'对应本附件的[0,{(right-left)/FPS:.3f})秒。附件时间从0开始；下列问题括号中的成片编号单位为帧。'
                    '仅回答窗口内能看见和听见的内容，分开记录观察与推测，认不清可答未知。'+args['question'])
        return view,question,{'version':version,'out':[left,right],'media_sha256':sha(view)}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('root',type=Path)
    parser.add_argument('archive',type=Path)
    parser.add_argument('--request',required=True)
    parser.add_argument('--parent',required=True,type=Path)
    parser.add_argument('--replicates',type=int,default=2)
    parser.add_argument('--arms',nargs='+',choices=ARM_SWITCHES,default=['base','coordinates','view'])
    parser.add_argument('--prefix',required=True)
    args=parser.parse_args()
    root=args.root
    req=read(args.archive/'ledger'/args.request/'request.json')
    state=json.loads(req['prompt'][req['prompt'].index('{'):])
    scene=state['创作约定']
    inputs=root/'input'
    if not inputs.exists():
        shutil.copytree(args.archive/'input', inputs)
    if [sha(inputs/(name+'.jpg'))+'.jpg' for name in read(inputs/'sources.json')] != req['media']:
        raise ValueError('输入拼图与历史请求不符')
    if read(inputs/'clock.json')['lines'] != state['固定对白']:
        raise ValueError('对白时钟已更改')
    seed=root/'replay-seed.json'
    if seed.exists() and state != read(seed):
        raise ValueError('已有不同父状态')
    save(seed,state)
    gate=Gateway(root)
    modes=[(name,*switches) for name,switches in ARM_SWITCHES.items() if name in args.arms]
    def run(job):
        repeat,(label,coords,view)=job
        replay=Replay(seed,args.parent,coords,view)
        agent=Dialogue(root,False)
        agent.brief=scene
        return execute(root,gate,'G11',f'{args.prefix}-{repeat}-{label}',agent,replay=replay)
    jobs=[(rep,mode) for rep in range(1,args.replicates+1) for mode in modes]
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(run,jobs))


if __name__=='__main__':
    main()
