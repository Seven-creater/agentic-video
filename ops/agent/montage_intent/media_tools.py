"""Frame-addressed source evidence and sample-locked editing for a short matched-pair experiment."""
import hashlib
import json
import subprocess
import tempfile
import wave
from pathlib import Path

import cv2
from PIL import Image, ImageDraw, ImageFont

FPS = 30
TOTAL = 150
SPEECH_START = 60

def read(path):
    return json.loads(path.read_text())

def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.writing')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temporary.replace(path)

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def ff(*arguments):
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, arguments)], check=True)

def inspect(path):
    return json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)]))['streams']

def audio_hash(path):
    return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-map','0:a:0','-c','copy','-f','hash','-hash','sha256','-']).decode().strip()

def prepare(root, pool, observations, stems, clock):
    inputs = root/'input'
    inputs.mkdir(parents=True, exist_ok=True)
    source = {}
    catalog = {}
    for name in ['K','R']:
        film = pool/(name+'.mp4')
        cap = cv2.VideoCapture(str(film))
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        assert count and round(cap.get(cv2.CAP_PROP_FPS),4)==FPS
        source[name] = {'path':str(film.resolve()),'frames':count,'sha256':sha(film)}
        # Uniform coverage, independent of either target or any past cut.
        indices = list(range(0,count,30))
        columns = 5
        rows = (len(indices)+columns-1)//columns
        board=Image.new('RGB',(columns*224,rows*155),'#fafafa')
        draw=ImageDraw.Draw(board)
        try: font=ImageFont.truetype('DejaVuSans.ttf',19)
        except OSError: font=ImageFont.load_default(size=19)
        for j, index in enumerate(indices):
            cap.set(cv2.CAP_PROP_POS_FRAMES,index)
            ok,bgr=cap.read()
            assert ok
            img=Image.fromarray(cv2.resize(bgr,(220,124),interpolation=cv2.INTER_AREA)[:,:,::-1])
            x,y=(j%columns)*224,(j//columns)*155
            board.paste(img,(x,y))
            draw.text((x+5,y+125),f'{name} {index}',font=font,fill='#171717')
        cap.release()
        board.save(inputs/(name+'.jpg'),quality=86)
        for f in sorted(observations.glob(name+'-*.json')):
            catalog[f.stem]=read(f)
    line=next(d for d in read(clock) if d['text']=='这个怎么样')
    lo,hi=line['source_trim_samples']
    original=stems/(str(line['stem'])+'.wav')
    with wave.open(str(original),'rb') as reader:
        assert reader.getparams()[:3]==(1,2,24000)
        reader.setpos(lo)
        phrase=reader.readframes(hi-lo)
    track=bytearray(TOTAL*800*2)
    start=SPEECH_START*800*2
    track[start:start+len(phrase)]=phrase
    with wave.open(str(inputs/'line.wav'),'wb') as writer:
        writer.setparams((1,2,24000,0,'NONE',''))
        writer.writeframes(track)
    ff('-i',inputs/'line.wav','-c:a','aac','-b:a','96k',inputs/'line.m4a')
    save(inputs/'sources.json',source)
    save(inputs/'catalog.json',catalog)
    save(inputs/'clock.json',{'text':line['text'],'speaker':line['role'],'original_stem_sha256':sha(original),
         'original_sample_range':[lo,hi],'rate':24000,'sample_range':[start//2,start//2+len(phrase)//2],
         'total_frames':TOTAL,'fps':FPS,'audio_sha256':audio_hash(inputs/'line.m4a')})

def checked(rows, length, sources):
    if not isinstance(rows,list) or not rows: raise ValueError('剪辑表需要至少一刀')
    pos=0
    for i,r in enumerate(rows,1):
        if not isinstance(r,dict) or r.get('source') not in sources: raise ValueError(f'第{i}刀的素材名无效')
        start,duration=r.get('start'),r.get('frames')
        if type(start) is not int or type(duration) is not int or duration<=0 or start<0 or start+duration>sources[r['source']]['frames']:
            raise ValueError(f'第{i}刀源范围越界或刀长无效')
        pos+=duration
    if pos!=length: raise ValueError(f'所给刀长合计{pos}帧，应为{length}帧')
    return [{k:r[k] for k in ('source','start','frames')} for r in rows]

def expand(rows):
    return [(r['source'],i) for r in rows for i in range(r['start'],r['start']+r['frames'])]

def subrows(rows,left,right):
    out=[]
    pos=0
    for row in rows:
        a,b=max(left,pos),min(right,pos+row['frames'])
        if a<b: out.append({'source':row['source'],'start':row['start']+a-pos,'frames':b-a})
        pos+=row['frames']
    return out

def render(root,rows,out,*,total=TOTAL):
    inputs=root/'input'
    sources=read(inputs/'sources.json')
    checked(rows,total,sources)
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        movie=Path(tmp)/'film.mp4'
        proc=subprocess.Popen(['ffmpeg','-nostdin','-loglevel','error','-y','-f','rawvideo','-pix_fmt','bgr24',
           '-s','1280x720','-r','30','-i','-','-i',str(inputs/'line.m4a'),'-map','0:v','-map','1:a','-c:v',
           'libx264','-threads','2','-preset','veryfast','-crf','17','-c:a','copy','-pix_fmt','yuv420p','-movie_timescale','24000','-movflags','+faststart',str(movie)],stdin=subprocess.PIPE)
        try:
            for r in rows:
                cap=cv2.VideoCapture(sources[r['source']]['path'])
                cap.set(cv2.CAP_PROP_POS_FRAMES,r['start'])
                for _ in range(r['frames']):
                    ok,frame=cap.read()
                    if not ok: raise IOError('源视频读帧失败')
                    proc.stdin.write(frame.tobytes())
                cap.release()
        finally:
            proc.stdin.close()
            code=proc.wait()
        assert code==0 and int(inspect(movie)[0]['nb_frames'])==total and audio_hash(movie)==audio_hash(inputs/'line.m4a')
        movie.replace(out)

def pair(left,right,out,*,silent=False,low=False):
    width=480 if low else 640
    height=width*9//16
    vf=f'[0:v]scale={width}:{height}[l];[1:v]scale={width}:{height}[r];[l][r]hstack=inputs=2[v]'
    audio=['-an'] if silent else ['-map','0:a:0','-c:a','copy']
    ff('-i',left,'-i',right,'-filter_complex',vf,'-map','[v]',*audio,'-c:v','libx264','-r',12 if low else 30,
       '-threads',2,'-preset','veryfast','-crf',20,'-movflags','+faststart',out)

def proxy(source,out,silent=False):
    ff('-i',source,'-vf','fps=12,scale=640:360',*(['-an'] if silent else ['-c:a','copy']),
       '-c:v','libx264','-threads',2,'-preset','veryfast','-crf',21,'-movflags','+faststart',out)

