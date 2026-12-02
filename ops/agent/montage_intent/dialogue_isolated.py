"""Blind localization control. Retain neighboring picture, isolate only the target audio on its original frames."""
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from dialogue_blind import freeze
from experiment import observation
from media_tools import ff, inspect, read, save, sha
from model_request import Gateway


def run(root):
    frozen=freeze(root)
    clock=read(root/'input/clock.json')
    fps=clock['fps']
    total=clock['total_frames']
    jobs=read(root/'blind-key.json')
    gate=Gateway(root)
    directory=root/'isolated-media'
    directory.mkdir(exist_ok=True)
    def one(job):
        original=Path(job['media'])
        assert sha(original)==next(row['sha256'] for row in frozen if row['name']==job['arm'])
        sample_rate=int(next(s['sample_rate'] for s in inspect(original) if s['codec_type']=='audio'))
        scale=Fraction(sample_rate,fps)
        if scale.denominator!=1: raise ValueError('Exact sample/frame conversion required')
        first,last=job['out']
        left,right=max(0,first-18),min(total,last+18)
        clip=directory/(job['key']+'.mp4')
        vf=f'trim=start_frame={left}:end_frame={right},setpts=PTS-STARTPTS,scale=640:360'
        af=(f'atrim=start_sample={first*scale}:end_sample={last*scale},asetpts=PTS-STARTPTS,'
            f'adelay={(first-left)*scale}S:all=1,apad,atrim=end_sample={(right-left)*scale}')
        ff('-i',original,'-vf',vf,'-af',af,'-threads',2,'-c:v','libx264','-preset','veryfast','-crf',19,
           '-c:a','aac','-b:a','128k','-movie_timescale',sample_rate,'-movflags','+faststart',clip)
        assert int(next(s['nb_frames'] for s in inspect(clip) if s['codec_type']=='video'))==right-left
        prompt=('独立看这条匿名带声短片。只有一段人声，复述听到的词，判断这句话看起来是谁说的。'
                '用外观或衣着唯一描述发言者。分不清请写不确定。返回 JSON，字段为 heard、speaker、basis（直接可见或依声音猜测的理由）、'
                'visibility（画内、画外或不清楚）。')
        key='iso-'+job['key']
        response=gate.call(key,'qwen',prompt,media=[clip],limit=700)
        save(root/'isolated-judgments'/(job['key']+'.json'),{**observation(response),'window':[left,right],'source_hash':sha(original),'media_sha256':sha(clip)})
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one,reversed(jobs)))


if __name__=='__main__':
    run(Path(sys.argv[1]))
