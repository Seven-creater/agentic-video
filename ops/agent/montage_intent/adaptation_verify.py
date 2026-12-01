"""Verify the blinded render against frozen picture, voice and reference handoffs."""
from pathlib import Path
import sys,subprocess
import cv2
import numpy as np
from media_tools import read,save,inspect,sha,audio_hash
def pcm(p):
    return np.frombuffer(subprocess.check_output(['ffmpeg','-v','error','-i',p,'-map','0:a:0','-ar','24000','-ac','1','-f','s16le','-']),'<i2').astype(float)
def verify(root):
    shared=root/'共享';public=root/'匿名看片';key=read(root/'分组密钥.json')
    ctx=read(root/'run-on/context.json');cue=ctx.pop('辨识线索')
    assert cue==read(shared/'reference-read/output.json')['recognition'] and ctx==read(root/'run-off/context.json')
    compare=public/'双版并排.mp4';cap=cv2.VideoCapture(str(compare))
    fps=cap.get(cv2.CAP_PROP_FPS);assert fps==30
    off=0;summary={};snd=pcm(compare)
    counts={k:int(inspect(public/(k+'.mp4'))[0]['nb_frames']) for k in key}
    for side,branch in key.items():
        src=root/branch;final=read(src/'freeze.json');v=src/f'v{final["version"]}'
        total=counts[side];film=public/(side+'.mp4'); assert sha(film)==final['film']
        assert audio_hash(film)==audio_hash(public/('听'+side+'.mp4'))
        for req in src.glob('ledger/*/request.json'):
            arg=read(req)
            assert sha(shared/'reference.mp4') not in arg['media']
            if branch=='run-off': assert cue['turn'] not in arg['prompt']
        starts=[e['src'][0] for e in read(v/'executed-cuts.json')]
        used=np.zeros(489,dtype=int)
        for e in read(v/'executed-cuts.json'):
            a,b=e['src'];used[a:b]+=1
        errors=[]
        for t in sorted({0,total//3,2*total//3,max(0,total-3)}):
            cap.set(cv2.CAP_PROP_POS_FRAMES,off+t);ok,pic=cap.read();assert ok
            for idx,lab in enumerate(key):
                pane=pic[76:,idx*960:(idx+1)*960]
                if t<counts[lab]:
                    orig=cv2.VideoCapture(str(public/(lab+'.mp4')));orig.set(cv2.CAP_PROP_POS_FRAMES,t);ok,im=orig.read();orig.release();assert ok
                    expected=cv2.resize(im,(960,540),interpolation=cv2.INTER_AREA)
                else:expected=np.zeros_like(pane)
                errors.append(float(np.abs(expected.astype(float)-pane).mean()))
        # Streaming AAC adds codec padding between passes; allow a few milliseconds in either direction.
        ref=pcm(film)[:total*800]
        beg=off*800
        shifts=list(range(-2400,2401,32))
        def similarity(delta):
            lo=4000;hi=min(len(ref)-4000,len(snd)-beg-4000)
            a=ref[lo:hi:8];b=snd[beg+lo+delta:beg+hi+delta:8];return float(np.dot(a,b)/(np.linalg.norm(a)*np.linalg.norm(b)+1e-7))
        best=max(shifts,key=similarity)
        best=max(range(best-31,best+32),key=similarity)
        corr=similarity(best)
        assert corr>.95 and max(errors)<6,(side,corr,errors)
        summary[side]={'frames':total,'checked_comparison_frames_per_panel':len(errors)//2,'maximum_mean_picture_error_0_255':round(max(errors),3),'audio_correlation':round(corr,5),'audio_offset_samples_at_24k':best,'aac_identical_in_single_pass':True,'unique_source_frames':int(np.count_nonzero(used)),'source_frames_used_more_than_once':int(np.count_nonzero(used>1)),'sha256':sha(film)}
        off+=total
    assert abs(int(cap.get(cv2.CAP_PROP_FRAME_COUNT))-off)<=1
    cap.release();save(root/'匿名交付校验.json',summary)
if __name__=='__main__':verify(Path(sys.argv[1]).resolve())
