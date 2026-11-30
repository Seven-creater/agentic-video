from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json,shutil,sys
from model_request import Gateway
from media_tools import read,save,sha,inspect,audio_hash
r=Path('/tmp/lk_relation_gate_1130');old=Path('/tmp/likeyou_four_1130');lib=read(old/'catalog.json');gw=Gateway(r);prefix='lk-relgate-1130v1'
def compact(x):return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def ask(key,question,media=(),limit=1450,validate=None):
 error=''
 for n in range(3):
  rep=gw.call(prefix+'-'+key+(f'-redo{n}' if n else ''),'glm',question+error,media,limit=limit if n==0 else min(3200,limit+900))
  try:
   obj=json.loads(rep['choices'][0]['message']['content'].strip().removeprefix('```json').removesuffix('```').strip())
   if validate and not validate(obj):raise ValueError('字段、范围或编号不合法')
   return obj
  except (ValueError,TypeError,KeyError,AttributeError) as e:error=' 上次回包未能按要求读取；请重新输出完整、简短的 JSON。'+str(e)[:100]
 raise RuntimeError(key+' no valid receipt')
def run():
 ref=old/'reference.mp4'
 asr=read(Path('/tmp/candidate_gold_1130/23-asr.json'));assert asr['source_sha256']==sha(ref)
 transcript=[[v['source_start_s'],v['source_end_s'],v['text']] for v in asr['segments']]
 refbrief=ask('reference','独立看原片，结合原始ASR时间和画面字幕：'+compact(transcript)+'。识别对白与叙事变化。返回 JSON 含 story（一句话）、beats（谁先与谁互动，后来与谁，收尾关系）、voice（按源片时间列出台词或听不清，谁说的）。ASR可能误听，清楚可见的字幕优先。只记参考片；总字数不超过350字。',[ref],2100,lambda o:all(k in o for k in ('story','beats','voice')))
 save(r/'reference.json',refbrief)
 def choose(k,task,opts,n0,n1):
  q=task+'。从目录中选真实编号。输出 JSON {"picks":["编号"],"why":"简短理由"}。'+f'选{n0}到{n1}个不同编号。原声固定，不可改词，自选演员。'+compact(refbrief)+' 目录 '+compact(opts)
  return ask(k,q,limit=1500,validate=lambda o:isinstance(o.get('picks'),list) and n0<=len(o['picks'])<=n1 and all(k in opts for k in o['picks']) and len(set(o['picks']))==len(o['picks']))
 sc=lib['scenes'];ks=sorted(sc);pages=[ks[i:i+65] for i in range(0,len(ks),65)]
 def nominate(i):
  return choose('page'+str(i),'你是唯一剪辑师。从本页提名能配原声、用互动与剪辑表达这条参考的场景',{k:sc[k] for k in pages[i]},1,4)
 with ThreadPoolExecutor(3) as ex:noms=list(ex.map(nominate,range(len(pages))))
 ids=[k for z in noms for k in z['picks']]
 scenes=choose('scenes','选择合用场景供下一步选具体窗口',{k:sc[k] for k in ids},2,6)
 opts={k:[v['frames'],v['people'],str(v['action'])[:220],str(v['speech'])[:120]] for k,v in lib['windows'].items() if k.split(':')[0] in scenes['picks']}
 sel=choose('windows','挑一组可从头剪到结尾的真实素材窗口，考虑同场反打与跨场衔接',opts,min(6,len(opts)),min(12,len(opts)))
 save(r/'common.json',dict(pages=pages,nominations=noms,scenes=scenes,windows=sel,reference=refbrief))
 print('shared slate',sel,flush=True)
if __name__=='__main__':run()
