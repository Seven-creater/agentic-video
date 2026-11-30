"""Render frame-indexed choices with the frozen AAC and emit original source PTS per frame."""
import argparse
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from bisect import bisect_left

from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import read
from omni_story.agent.session import digest
from omni_story.library.state import write_json


from omni_story.agent.source_frames import ff, stream_hash, framecount, native_asset, map_projected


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
