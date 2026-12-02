"""Package frozen dialogue edits and verify every decoded source frame and original audio packet."""
import argparse
from fractions import Fraction
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from media_tools import audio_hash, expand, ff, read, save, sha
from publish import ledger


def streams(file, selector, entries):
    cmd=['ffprobe','-v','error','-select_streams',selector,'-show_entries',entries,'-of','json',str(file)]
    return json.loads(subprocess.check_output(cmd))


def gray(file):
    cap=cv2.VideoCapture(str(file))
    frames=[]
    try:
        while True:
            ok,pic=cap.read()
            if not ok: break
            small=cv2.resize(cv2.cvtColor(pic,cv2.COLOR_BGR2GRAY),(128,72),interpolation=cv2.INTER_AREA)
            frames.append(small)
    finally:
        cap.release()
    return np.asarray(frames,dtype=np.int16)


def deliver(root,out):
    out.mkdir(parents=True,exist_ok=True)
    inputs=root/'input'
    arms=read(root/'frozen.json')
    clock=read(inputs/'clock.json')
    sources=read(inputs/'sources.json')
    imgs={k:gray(v['path']) for k,v in sources.items()}
    calls=ledger(root)
    metrics={}
    audio_packets=streams(inputs/'line.m4a','a:0','packet=pts,dts,duration,size')
    before,after=[Path(arm['film']) for arm in arms]
    for arm,title in zip(arms,['改前','改后']):
        run=arm['name']
        folder=root/'runs'/run
        final=read(folder/'final.json')
        film=Path(arm['film'])
        assert sha(film)==arm['sha256']
        edit=read(film.parent/'edit.json')
        mapping=expand(edit['cuts'])
        visible=gray(film)
        expected=np.asarray([imgs[k][i] for k,i in mapping])
        worst=float(np.abs(visible-expected).mean(axis=(1,2)).max())
        assert len(mapping)==len(visible)==clock['total_frames'] and worst<3.0
        assert streams(film,'a:0','packet=pts,dts,duration,size')==audio_packets
        timing=streams(film,'v:0','stream=time_base:frame=best_effort_timestamp')
        unit=Fraction(timing['streams'][0]['time_base'])
        assert all(Fraction(i,clock['fps'])==unit*row['best_effort_timestamp'] for i,row in enumerate(timing['frames']))
        trace=read(folder/'trace.json')
        costs=[row for key,values in calls.items() if key.startswith(run+'-') for row in values]
        token=sum(row['tokens'] or 0 for row in costs)
        assert token==final['tokens']
        metrics[run]={'total_tokens':token,'requests':len(costs),'actions':sum(len(row['tools']) for row in costs),
                      'success':sum('result'in e for e in trace),'reads':final['watches'],'status':final['status'],
                      'cuts':len(edit['cuts']),'versions':final['versions'],'worst_frame_mae':round(worst,3),'audio_packets_equal':True}
        shutil.copyfile(film,out/(title+'.mp4'))
    with tempfile.TemporaryDirectory() as tmp:
        label=Path(tmp)/'labels.png'
        pic=Image.new('RGB',(1920,48),'#1c262c')
        pen=ImageDraw.Draw(pic)
        font=ImageFont.truetype('/System/Library/Fonts/STHeiti Medium.ttc',26)
        for x,s in [(17,'改前'),(977,'改后')]:
            pen.text((x,7),s,font=font,fill='white')
        pic.save(label)
        result=out/'改前改后_同声并排.mp4'
        vf='[0:v]scale=960:540[l];[1:v]scale=960:540[r];[l][r]hstack[body];[2:v]format=yuv420p[h];[h][body]vstack=shortest=1[v]'
        ff('-i',before,'-i',after,'-loop',1,'-framerate',clock['fps'],'-i',label,'-filter_complex',vf,'-map','[v]','-map','0:a:0',
           '-c:v','libx264','-pix_fmt','yuv420p','-threads',2,'-preset','veryfast','-crf',18,'-c:a','copy','-movie_timescale','24000','-movflags','+faststart',result)
        assert int(streams(result,'v:0','stream=nb_frames')['streams'][0]['nb_frames'])==clock['total_frames']
        assert audio_hash(result)==clock['audio_sha256'] and streams(result,'a:0','packet=pts,dts,duration,size')==audio_packets
    save(root/'qa.json',metrics)
    save(root/'costs.json',calls)


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('root',type=Path)
    cli.add_argument('out',type=Path)
    args=cli.parse_args()
    deliver(args.root,args.out)
