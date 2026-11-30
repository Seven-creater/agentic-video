"""Render frame-indexed choices with the frozen AAC and emit original source PTS per frame."""
import argparse
import fcntl
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from bisect import bisect_left

from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import read
from omni_story.agent.session import digest
from omni_story.library.state import write_json
from omni_story.library.media import sha256_file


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
    with (folder/'.render.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _render_locked(data, folder, cache)


def _render_locked(data,folder,cache):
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
    receipt_file = folder/'verified.json'
    audio_hash = stream_hash(data['audio'], 'a')
    signature = digest(['frozen-remux-v2', [part.name for part in parts],
                        data['frames'], sha256_file(data['audio'])])
    previous = read(receipt_file) if receipt_file.exists() else {}
    if not (dest.exists() and previous.get('signature') == signature
            and previous.get('output_sha256') == sha256_file(dest)):
        with TemporaryDirectory(dir=folder) as tmp:
            pending = Path(tmp)/'film.mp4'
            ff('-f','concat','-safe','0','-i',folder/'parts.txt','-i',data['audio'],'-map','0:v:0','-map','1:a:0',
               '-c','copy','-movflags','+faststart',pending)
            if framecount(pending)!=data['frames'] or stream_hash(pending,'a')!=audio_hash:
                raise ValueError('Delivery violates frozen audio or frame count')
            ff('-xerror','-i',pending,'-f','null','-')
            pending.replace(dest)
    write_json(folder/'frames.json',map_projected(edit['mapping'],actual,edit['cuts']))
    write_json(receipt_file,dict(frames=data['frames'],aac=audio_hash,decoded=True,
                                 signature=signature,output_sha256=sha256_file(dest)))
    if data.get('full_frame_subtitles'):
        from finish_frozen_picture import finish
        return finish(dest, folder/'film.full.mp4', [c['frames'] for c in edit['cuts']], data['full_frame_subtitles'])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case',type=Path);parser.add_argument('target',type=Path)
    parser.add_argument('--archive',action='store_true');parser.add_argument('--cache',type=Path,required=True)
    parser.add_argument('--subtitle-model', type=Path, help='另存全画幅去源字幕版 film.full.mp4，使用本机 LaMa ONNX')
    parser.add_argument('--ocr-artifact', type=Path, help='可选，绑定冻结成片哈希的 Vision OCR；缺省由 macOS 本地检测')
    args=parser.parse_args()
    data=read(args.case)
    if args.ocr_artifact and not args.subtitle_model:
        parser.error('--ocr-artifact requires --subtitle-model')
    if args.subtitle_model:
        if args.archive:
            parser.error('字幕导出适用于冻结成片')
        data['full_frame_subtitles']={'model':str(args.subtitle_model)}
        if args.ocr_artifact:
            data['full_frame_subtitles']['ocr_artifact']=str(args.ocr_artifact)
    (archive if args.archive else render)(data,args.target,args.cache)
