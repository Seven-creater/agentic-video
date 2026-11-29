"""Render frame-indexed choices with the frozen AAC and emit original source PTS per frame."""
import argparse
from fractions import Fraction
from pathlib import Path
import json
import subprocess
from tempfile import TemporaryDirectory
from bisect import bisect_left

from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import read
from omni_story.agent.session import digest
from omni_story.library.state import write_json


def ff(*args):
    return subprocess.check_output(['ffmpeg','-nostdin','-hide_banner','-loglevel','error',
        '-y','-threads','1',*map(str,args)])


def stream_hash(path,kind):
    return ff('-i',path,'-map','0:'+kind+':0','-c','copy','-f','hash','-hash','sha256','-').decode().strip()


def framecount(path):
    return int(subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
        '-show_entries','stream=nb_frames','-of','csv=p=0',path]))


def native_asset(root, record):
    root.mkdir(parents=True,exist_ok=True)
    key=digest([record['source_sha'],record['start'],record['frames']])
    film=root/(key+'.mp4')
    meta=root/(key+'.json')
    if film.exists() and meta.exists():return film,read(meta)
    n=record['frames']
    with TemporaryDirectory(dir=root) as temp:
        tmp=Path(temp)
        ff('-ss',record['start'],'-copyts','-i',record['source'],'-map','0:v:0','-an',
           '-vf',f'trim=end_frame={n},settb=1/30,setpts=N,scale=960:540,setsar=1',
           '-frames:v',n,'-c:v','libx264','-threads','2','-preset','veryfast','-bf','0','-crf','16',
           '-stats_enc_pre',tmp/'map','-stats_enc_pre_fmt','{n} {ptsi} {tbi}',tmp/'media.mp4')
        rows=[s.split() for s in (tmp/'map').read_text().splitlines()]
        if len(rows)!=n or framecount(tmp/'media.mp4')!=n:
            raise ValueError(f'Unexpected source length in {film}')
        pts=[int(v[1]) for v in rows];timebase=rows[0][2]
        if any(x>=y for x,y in zip(pts,pts[1:])) or abs(float(Fraction(timebase))*pts[0]-record['start'])>0.06:
            raise ValueError('Source presentation timestamps do not match requested seek')
        (tmp/'media.mp4').replace(film)
        write_json(meta,dict(pts=pts,time_base=timebase))
    return film,read(meta)


def map_projected(mapping, actual, cuts):
    for c in mapping:
        for part in c['voiced']+c['recording']:
            lo,hi=part['output']
            part['source_pts']=[actual[i][0] for i in range(lo,hi)]
            part['source_time_base']=actual[lo][1]
    return mapping


def archive(data,out,cache):
    """Reproduce the archive's seek and fps filter to recover its original frame selections."""
    srcs=data.get('baseline_pool',data['pool'])
    cuts=data['baseline']
    actual=[]
    for cut in cuts:
        src=srcs[cut['shot']]
        _,native=native_asset(cache,src)
        start=src['start']
        # Older intermediate files were extracted as whole shots with fps=30,
        # then trimmed by integer frame index. The other path sought for each cut.
        intermediate='baseline_pool' in data
        seek=start if intermediate else start+cut['offset']/30
        n=src['frames'] if intermediate else cut['frames']
        vf='fps=30' if intermediate else 'setpts=PTS-STARTPTS,fps=30'
        path=cache/(digest([src['source_sha'],seek,n,vf])+'.legacy.json')
        if not path.exists():
            with TemporaryDirectory(dir=cache) as tmp:
                log=Path(tmp)/'stats'
                ff('-ss',seek,'-i',src['source'],'-map','0:v:0','-an','-vf',vf,'-frames:v',n,
                   '-stats_enc_pre',log,'-stats_enc_pre_fmt','{ptsi} {tbi}','-f','null','-')
                rows=[s.split() for s in log.read_text().splitlines()]
                if len(rows)!=n:raise ValueError('archive provenance length mismatch')
                tick=Fraction(native['time_base'])
                pts=native['pts']
                result=[]
                for point,tb in rows:
                    target=(Fraction(point)*Fraction(tb)+Fraction(str(seek)))/tick
                    i=bisect_left(pts,target)
                    choices=pts[max(0,i-1):i+1]
                    near=min(choices,key=lambda x:abs(x-target))
                    if abs(float((near-target)*tick))>.001:
                        raise ValueError(f'Unresolved archival PTS {seek}, {target}, {near}')
                    result.append(near)
                write_json(path,result)
        pts=read(path)
        if intermediate:pts=pts[cut['offset']:cut['offset']+cut['frames']]
        actual.extend((v,native['time_base']) for v in pts)
    mapping=align(data['cues'],cuts,srcs,data['frames'])
    write_json(out,map_projected(mapping,actual,cuts))


def render(data,folder,cache):
    edit=read(folder/'edit.json')
    assets={}; parts=[];actual=[]
    for cut in edit['cuts']:
        shot=cut['shot'];record=data['pool'][shot]
        if shot not in assets:assets[shot]=native_asset(cache,record)
        source,metadata=assets[shot]
        off,n=cut['offset'],cut['frames']
        actual.extend((v,metadata['time_base']) for v in metadata['pts'][off:off+n])
        part=cache/(digest([source.name,off,n,'normalized-picture-v1'])+'.mp4')
        if not part.exists():
            with TemporaryDirectory(dir=cache) as tmp:
                dest=Path(tmp)/'part.mp4'
                ff('-i',source,'-an','-vf',f'trim=start_frame={off}:end_frame={off+n},setpts=PTS-STARTPTS',
                   '-c:v','libx264','-threads','2','-preset','veryfast','-bf','0','-crf','17',dest)
                if framecount(dest)!=n:raise ValueError('Short rendered part')
                dest.replace(part)
        parts.append(part.resolve())
    (folder/'parts.txt').write_text(''.join(f"file '{p}'\n" for p in parts))
    dest=folder/'film.mp4'
    if not dest.exists():
        ff('-f','concat','-safe','0','-i',folder/'parts.txt','-i',data['audio'],'-map','0:v:0','-map','1:a:0',
           '-c','copy','-movflags','+faststart',dest)
    if framecount(dest)!=data['frames'] or stream_hash(dest,'a')!=stream_hash(data['audio'],'a'):
        raise ValueError('Delivery violates frozen audio or frame count')
    ff('-i',dest,'-f','null','-')
    write_json(folder/'frames.json',map_projected(edit['mapping'],actual,edit['cuts']))
    write_json(folder/'verified.json',dict(frames=data['frames'],aac=stream_hash(dest,'a'),decoded=True))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case',type=Path);parser.add_argument('target',type=Path)
    parser.add_argument('--archive',action='store_true');parser.add_argument('--cache',type=Path,required=True)
    args=parser.parse_args()
    (archive if args.archive else render)(read(args.case),args.target,args.cache)
