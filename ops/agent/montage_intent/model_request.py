"""Idempotent bridge to configured production and blinded readout models."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError

def worker():
    from omni_story.agent.recorded_edit import Decisions
    from omni_story.library.question_first import http_post
    from omni_story.library.state import write_json
    from omni_story.api import QwenAPI
    req=json.load(sys.stdin)
    key=req['key']
    if not re.fullmatch('[a-zA-Z0-9_-]+',key): raise ValueError('invalid request id')
    root=Path(__file__).resolve().parent
    cfg=Path('/home/ubuntu/apps/agentic-video/server.json')
    folder=root/'receipts'/key
    folder.mkdir(parents=True,exist_ok=True)
    signature=hashlib.sha256(json.dumps(req,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    sent=folder/'sent'
    reply=folder/'response.json'
    if sent.exists():
        if sent.read_text()!=signature or not reply.exists(): raise RuntimeError('previous request unresolved or changed')
    else:
        with sent.open('x') as f: f.write(signature)
        start=time.monotonic()
        files=[root/'media'/m for m in req['media']]
        for f in files: assert hashlib.sha256(f.read_bytes()).hexdigest()==f.stem
        if req['engine']=='glm':
            client=Decisions(folder,cfg)
            content=[]
            for f in files:
                kind='video' if f.suffix=='.mp4' else 'image'
                mime='video/mp4' if kind=='video' else 'image/jpeg'
                url='data:'+mime+';base64,'+base64.b64encode(f.read_bytes()).decode()
                content.append({'type':kind+'_url',kind+'_url':{'url':url}})
            content.append({'type':'text','text':req['prompt']})
            payload={'model':client.model,'messages':[{'role':'user','content':content if files else req['prompt']}],
                     'temperature':0.2,'max_tokens':req['max_tokens'],'thinking':{'type':'disabled'}}
            if req['tools']:payload.update(tools=req['tools'],tool_choice='auto')
            else:payload['response_format']={'type':'json_object'}
            try: answer=http_post(client.url,{'Authorization':'Bearer '+client.key,'Content-Type':'application/json'},payload)
            except HTTPError as e:answer={'error':{'code':e.code,'message':e.read().decode(errors='replace')[:700]}}
        else:
            assert len(files)==1 and files[0].suffix=='.mp4' and not req['tools']
            os.environ['DASHSCOPE_API_KEY']=json.loads(cfg.with_name('credentials.json').read_text())['DASHSCOPE_API_KEY']
            answer=json.loads(QwenAPI().request(req['prompt'],media=files[0],fps=8,tokens=req['max_tokens'])['body_text'])
        for c in answer.get('choices',[]): c.get('message',{}).pop('reasoning_content',None)
        write_json(reply,{'response':answer,'seconds':round(time.monotonic()-start,3)})
    print(reply.read_text())

class Gateway:
    def __init__(self,root):
        self.root=root
        self.remote=os.environ['MONTAGE_SSH']
        self.sync=os.environ['MONTAGE_SYNC']
        self.host=os.environ['MONTAGE_HOST']
        self.dest=os.environ['MONTAGE_REMOTE_DIR']
        self.uploaded=set()
        self.lock=threading.Lock()
        self.slots=threading.Semaphore(3)

    def call(self,key,engine,prompt,media=(),tools=(),limit=1500):
        from media_tools import read,save,sha
        folder=self.root/'ledger'/key
        folder.mkdir(parents=True,exist_ok=True)
        names=[]
        for f in media:
            name=sha(f)+f.suffix
            names.append(name)
            with self.lock:
                if name not in self.uploaded and not (folder/'response.json').exists():
                    subprocess.run([self.sync,str(f.resolve(strict=True)),self.host+':'+self.dest+'/media/'+name],check=True,capture_output=True)
                    self.uploaded.add(name)
        for n in range(4):
            suffix='' if n==0 else '-retry'+str(n)
            req={'key':key+suffix,'engine':engine,'prompt':prompt,'tools':list(tools),'media':names,'max_tokens':limit}
            request=folder/('request'+suffix+'.json')
            result=folder/('response'+suffix+'.json')
            if request.exists(): assert read(request)==req
            else:save(request,req)
            if not result.exists():
                with self.slots:
                    command='cd '+self.dest+' && PYTHONPATH=../firstcut_transfer_1130/branch/src ../../.venv/bin/python model_request.py'
                    run=subprocess.run([self.remote,command],input=json.dumps(req,ensure_ascii=False),capture_output=True,text=True,timeout=480)
                    if run.returncode:raise RuntimeError(run.stderr[-700:])
                    save(result,json.loads(run.stdout))
            response=read(result)['response']
            if response.get('choices'):
                expected={'glm':'glm-5.3-flash','qwen':'qwen3.8-omni-flash'}[engine]
                assert response.get('model')==expected and isinstance(response.get('usage',{}).get('total_tokens'),int)
                return response
            error=response.get('error',{})
            if str(error.get('code')) not in ('429','1302','1305'):raise RuntimeError(str(error)[:650])
            time.sleep(2*(n+1))
        raise RuntimeError('provider throttling persisted')

if __name__=='__main__':worker()

