"""Run a matched dialogue edit in the existing montage loop, with optional cast evidence."""
import argparse
import copy
import json
import math
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
from PIL import Image, ImageDraw

from omni_story.agent.review_evidence import identified
from experiment import execute
from media_tools import FPS, audio_hash, expand, ff, inspect, read, save, sha
from model_request import Gateway


def board(frames, path, columns):
    width, height = 228, 128
    canvas = Image.new('RGB', (columns * width, math.ceil(len(frames) / columns) * (height + 20)), 'white')
    pen = ImageDraw.Draw(canvas)
    for index, (frame, label) in enumerate(frames):
        x, y = index % columns * width, index // columns * (height + 20)
        small = cv2.cvtColor(cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
        canvas.paste(Image.fromarray(small), (x, y))
        pen.text((x + 4, y + height + 1), label, fill='black')
    canvas.save(path, quality=87)


def indexed_frames(path, indices):
    cap = cv2.VideoCapture(str(path))
    try:
        for frame in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
            ok, picture = cap.read()
            if not ok:
                raise ValueError(f'Cannot decode {path.name} frame {frame}')
            yield picture
    finally:
        cap.release()


def prepare(root, pool, script, voice, videos):
    folder = root / 'input'
    folder.mkdir(parents=True, exist_ok=True)
    sources = {}
    for video in videos:
        path = (pool / video).resolve()
        stream = next(s for s in inspect(path) if s['codec_type'] == 'video')
        if stream['avg_frame_rate'] != f'{FPS}/1':
            raise ValueError('Normalize source footage to project FPS first')
        name, count = path.stem, int(stream['nb_frames'])
        sources[name] = {'path': str(path), 'frames': count, 'sha256': sha(path)}
    lines = read(script)
    audio = next(s for s in inspect(voice) if s['codec_type'] == 'audio')
    total = round(float(audio['duration']) * FPS)
    for prev, line in enumerate(lines):
        first,last=line['out']
        if not (0 <= first < last <= total) or (prev and lines[prev-1]['out'][1] > first):
            raise ValueError('Invalid dialogue interval')
    clock={'total_frames':total,'fps':FPS,'audio_sha256':audio_hash(voice),'lines':lines}
    if (folder/'clock.json').is_file():
        if read(folder/'clock.json')!=clock or read(folder/'sources.json')!=sources or audio_hash(folder/'line.m4a')!=clock['audio_sha256']:
            raise ValueError('Existing experiment has different inputs. Choose a fresh run directory.')
        if any(not (folder/(name+'.jpg')).is_file() for name in sources):
            raise ValueError('Existing experiment is missing a shared source sheet')
        return
    for name, source in sources.items():
        indices=range(0,source['frames'],FPS)
        board([(img,f'{name} {i}') for i,img in zip(indices,indexed_frames(source['path'],indices))],folder/(name+'.jpg'),5)
    shutil.copyfile(voice, folder/'line.m4a')
    save(folder/'sources.json', sources)
    save(folder/'clock.json', clock)


class Dialogue:
    brief_template = ('沿用参考的{scene}问答与固定原配音，自己从画面认出人物，决定每句怎么切。'
             '优先让当下发言者清楚入画，嘴可见时尽量对上起音与开合；遮挡时让观众认出谁在说即可。'
             '听者和物品只偶尔短切，换人时尤其注意发言归属。对白时钟是声音事实，不指定刀位。')

    def __init__(self, root, grounded, scene=''):
        self.grounded = grounded
        self.brief = self.brief_template.format(scene=scene)
        self.lines = read(root/'input'/'clock.json')['lines']

    def bind_sources(self, tools, sources):
        result = copy.deepcopy(tools)
        def visit(node):
            if isinstance(node, dict):
                if isinstance(node.get('properties'), dict) and 'source' in node['properties']:
                    node['properties']['source']['enum'] = list(sources)
                for value in node.values():
                    visit(value)
            elif isinstance(node, list):
                for value in node:
                    visit(value)
        visit(result)
        return result

    def submit_schema(self, original):
        tool = copy.deepcopy(original)
        params = tool['function']['parameters']
        fields = {k: {'type': 'string'} for k in ('role','appearance','source','evidence')}
        fields['frame'] = {'type':'integer'}
        params['properties']['cast'] = {'type':'array','description':'本版逐角色的视觉判断。role 取自对白，appearance 描述看见的外观，source/frame 指向支持身份的源帧，evidence 写现场依据，有歧义请注明。可在新版修订。','items':{'type':'object','properties':fields,'required':list(fields)}}
        params['required'].append('cast')
        return tool

    def validate_cast(self, cast, sources):
        roles = {line['role'] for line in self.lines}
        if not isinstance(cast,list) or len(cast)!=len(roles) or {c['role'] for c in cast}!=roles:
            raise ValueError('请为对白中每个角色给出自己的观察和一处可回看的源帧')
        for row in cast:
            if not row.get('appearance') or not row.get('evidence') or row['source'] not in sources or type(row['frame'])!=int or not 0<=row['frame']<sources[row['source']]['frames']:
                raise ValueError('角色依据需要外观、观察和池内有效帧号')
        return cast

    def review_packet(self, film, folder, rows, cast):
        mapping=expand(rows)
        samples=[]
        labels=[]
        table=[]
        for index,line in enumerate(self.lines,1):
            first,last=line['out']
            for out in (first,(first+last-1)//2,last-1):
                source,frame=mapping[out]
                samples.append(out)
                labels.append(f'L{index} OUT {out}  {source} {frame}')
            points=[(out,*mapping[out]) for out in range(first,last) if out==first or mapping[out-1]!=(mapping[out][0],mapping[out][1]-1)]
            table.append({'n':index,**line,'实际源段起点':points})
        sheet=folder/'dialogue.jpg'
        board(list(zip(indexed_frames(film,samples), labels)),sheet,6)
        packet={'角色假设':cast,'逐句':table}
        save(folder/'dialogue.json',packet)
        timing=[(i,line['role'],line['out']) for i,line in enumerate(self.lines,1)]
        return sheet, ('看实际带声片和逐句三张样帧。逐句看谁在说。表中角色是目标，独立观察实际画面，'
                       '口被挡时可按出镜认人；有疑问写未知。输出紧凑 JSON，严格用 '
                       '{"lines":[[句号,"实际发言人外观或未知","嘴可见/遮挡/未知"]],"fix":"需修的句号、短理由或无"}。'
                       '每句一项，外观最多10字，不要长解释。'
                       +json.dumps(timing,ensure_ascii=False,separators=(',',':')))

    def review_sections(self, film, folder):
        # The on-screen number identifies a sound interval only; it supplies no actor identity.
        half=(len(self.lines)+1)//2
        sections=[]
        for start in range(0,len(self.lines),half):
            lines=self.lines[start:start+half]
            first=lines[0]['out'][0]
            last=lines[-1]['out'][1]
            raw=folder/f'section-{start}-marked.mp4'
            view=folder/f'section-{start}.mp4'
            cap=cv2.VideoCapture(str(film))
            writer=cv2.VideoWriter(str(raw),cv2.VideoWriter_fourcc(*'mp4v'),FPS,(640,360))
            try:
                cap.set(cv2.CAP_PROP_POS_FRAMES,first)
                for idx in range(first,last):
                    ok,picture=cap.read()
                    if not ok:raise ValueError('Review frame missing')
                    picture=cv2.resize(picture,(640,360),interpolation=cv2.INTER_AREA)
                    num=next((i for i,line in enumerate(lines,start+1) if line['out'][0]<=idx<line['out'][1]),None)
                    if num:
                        cv2.rectangle(picture,(0,0),(72,27),(22,22,22),-1)
                        cv2.putText(picture,f'L{num}',(4,21),cv2.FONT_HERSHEY_SIMPLEX,.65,(255,255,255),1,cv2.LINE_AA)
                    writer.write(picture)
            finally:
                cap.release();writer.release()
            ff('-i',raw,'-ss',str(first/FPS),'-i',film,'-t',str((last-first)/FPS),'-map','0:v:0','-map','1:a:0',
               '-vf','fps=10','-c:v','libx264','-threads',2,'-c:a','aac','-movflags','+faststart',view)
            ids=list(range(start+1,start+len(lines)+1))
            request=(f'这是同一段对白的第 {ids} 句。画面左上角编号是当前句。看这个带声视频，每个编号分别像哪个人发声？'
                     '只用简短外观词，猜不到写未知。按编号顺序返回 JSON {"speakers":["外观",...],"fix":"最不清楚的编号或无"}。')
            sections.append((ids,request,view))
        return sections

    def complete_review(self,observation):
        if not isinstance(observation,dict) or observation.get('status')!='ok':
            return False
        result=observation.get('observation')
        rows=result.get('lines',[]) if isinstance(result,dict) else []
        return (isinstance(rows,list) and len(rows)==len(self.lines)
                and all(isinstance(item,list) and len(item)>=3 and str(item[0])==str(i)
                        and identified(item[1]) and isinstance(item[2],str) and item[2].strip() for i,item in enumerate(rows,1)))



if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('root',type=Path)
    cli.add_argument('pool',type=Path)
    cli.add_argument('sources',nargs='+')
    cli.add_argument('--scene', default='', help='Optional reference scene description')
    cli.add_argument('--reference-state', type=Path, help='GLM reference understanding with scenes and participants')
    cli.add_argument('--reference', type=Path, help='Original video to verify an ambiguous single-speaker clock')
    cli.add_argument('--script',type=Path,required=True)
    cli.add_argument('--voice',type=Path,required=True)
    args=cli.parse_args()
    if args.reference and not args.reference_state:
        cli.error('--reference needs --reference-state')
    prepare(args.root,args.pool,args.script,args.voice,args.sources)
    gate=Gateway(args.root)
    def run(name):
        dialogue=Dialogue(args.root,name=='after',args.scene)
        if dialogue.grounded and args.reference_state:
            from dialogue_reference_check import review_speakers
            from experiment import DECISIONS,VISUAL_READS,TOKEN_CAP
            context=read(args.reference_state)
            dialogue.scenes=context['scenes']
            gate.set_budget('cue-',DECISIONS+VISUAL_READS+2,TOKEN_CAP)
            dialogue.lines=review_speakers(args.root,args.reference,context,gate)
        return execute(args.root,gate,'G11',name,dialogue)
    with ThreadPoolExecutor(2) as executor:
        list(executor.map(run,['before','after']))
