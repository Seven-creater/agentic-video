from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json,math,re,shutil
from collections import Counter
from start import r,old,lib,gw,prefix,compact,ask
from assets import load_assets,source_note,sample_pages
from selection_trial import trial_cuts,observe_trial,edit_from_endpoints
from dialogue_loop import board,indexed_frames
from media_tools import read,save,sha,ff,render,inspect,proxy,audio_hash
import cv2
audio=Path.cwd()/'交付_20261130/双参考候选标准片/声音修订/23_固定音轨_轻配乐.m4a'
total=round(float(inspect(audio)[0]['duration'])*30)
MAX_REQUESTS=24;MAX_TOKENS=125000;MAX_REPLANS=2
def fn(name,desc,props):
 return {'type':'function','function':{'name':name,'description':desc,'parameters':{'type':'object','properties':props,'required':list(props)}}}
S={'type':'string'};I={'type':'integer'}
def records(label):
 return [read(f)['response'] for f in (r/'ledger').glob(prefix+'-'+label+'-*/response*.json')]
def budget(label,final=False):
 vals=records(label); tokens=sum(v.get('usage',{}).get('total_tokens',0) for v in vals)
 return len(vals)<MAX_REQUESTS-(0 if final else 5) and tokens+16000+(0 if final else 27000)<=MAX_TOKENS
def caller(label):
 def send(key,prompt,media=(),limit=1600,validate=None,final=False):
  if not budget(label,final):raise RuntimeError('预留成片预算')
  return ask(label+'-'+key,prompt,media,limit,validate)
 return send
def tool(label,key,msg,schemas,media=(),final=False,verify=None):
 err=''
 for i in range(3):
  if not budget(label,final):raise RuntimeError('工具预算已用尽')
  ans=gw.call(prefix+'-'+label+'-'+key+(f'-fix{i}' if i else ''),'glm',msg+err,media,tools=schemas,limit=2900)
  try:
   outs=ans['choices'][0]['message'].get('tool_calls') or [];assert len(outs)==1,'一次选择一个工具'
   choice=outs[0]['function'];name=choice['name'];assert name in [s['function']['name'] for s in schemas]
   a=json.loads(choice['arguments'])
   if verify:verify(name,a)
   return name,a
  except (ValueError,TypeError,KeyError,IndexError,AssertionError) as ex:err=' 上次调用未执行：'+str(ex)+ '。请重新给一份完整合法参数。'
 raise RuntimeError(key+' no valid action')
def time_facts():
 seg=read(Path('/tmp/candidate_gold_1130/23-asr.json'))['segments']
 return [[round(v['source_start_s'],2),round(v['source_end_s'],2),v['text']] for v in seg]
def active_state(pool,notes):
 return {k:{'frames':v['frames'],'observed':notes[k]} for k,v in pool.items()}
def trial(label,key,folder,pool,notes,brief,prev=None):
 send=caller(label)
 pages=sample_pages(folder/'sheets',pool)
 msg='从可用素材选三个能试出叙事关系的短镜头：开场、交接、结尾。自行选角；用姿态、对视和剪辑承接对白。每个短镜头不超过60帧且起帧加长度不能越界。目的只在检验画面能否讲清关系。提交 JSON {"cast":"角色外观与所扮身份","anchors":[{"beat":"叙事用途","source":"目录ID","start":0,"frames":30}]}，按上述顺序共3项。'+compact({'参考':brief,'可用素材与实看':active_state(pool,notes),'之前证据与决定':prev})
 def valid(o):
  trial_cuts(o,pool);return True
 proposal=send(key+'-design',msg,pages,limit=2000,validate=valid)
 def see(n,prompt,path):return send(key+'-part'+str(n),prompt,[path],limit=1000,validate=lambda o:bool(o.get('visible')))
 return observe_trial(folder,proposal,pool,see)
def prepare_common():
 c=read(r/'common.json');pool=read(r/'initial-pool.json');notes=read(r/'initial-notes.json')
 target=r/'initial-trial'
 state={'reference_sha':sha(old/'reference.mp4'),'audio_sha':sha(audio),'original_windows':list(pool),'limits':{'requests':MAX_REQUESTS,'tokens':MAX_TOKENS,'replans':MAX_REPLANS},'lock_A':'before_shared_trial','lock_B':'after_GLMMakesDecision'}
 save(r/'contract.json',state)
 for label in ['A','B']:
  folder=r/label;folder.mkdir(exist_ok=True)
  if label=='A':save(folder/'pool-lock.json',{'source_ids':list(pool),'at':'before_shared_trial'})
 result=trial('common','trial',target,pool,notes,c['reference'])
 save(r/'common-trial.json',result)
def retrieve(query,nominated,specific):
 def grams(s):
  return {s[j:j+2] for j in range(len(s)-1) if re.fullmatch('[\u3400-\u9fff]{2}',s[j:j+2])}
 q=grams(query);docs={k:grams(v[1]) for k,v in lib['scenes'].items()};df=Counter(w for d in docs.values() for w in d)
 def score(k):return sum(math.log((len(docs)+1)/(1+df[w])) for w in q&docs[k])
 hits=sorted(docs,key=lambda k:(-score(k),k))[:30]
 ids=list(dict.fromkeys(specific+nominated+hits));return {k:lib['scenes'][k] for k in ids}
def search(label,idx,act,pool,notes,state,ref,noms,folder):
 send=caller(label);requested=act.get('scenes',[]);target=retrieve(act['gap'],noms,requested)
 def picks(o,opts,hi):return isinstance(o.get('picks'),list) and 1<=len(o['picks'])<=hi and all(i in opts for i in o['picks']) and len(set(o['picks']))==len(o['picks'])
 msg='对照试剪发现的具体缺口，在可回看场次里挑1至4场继续查窗。可重新选角。输出JSON包含 picks 及 why。'+compact({'目标':ref,'缺口':act,'实帧核验':state,'场次':target})
 scenes=send(f'search{idx}-scenes',msg,limit=1700,validate=lambda o:picks(o,target,4))
 opts={k:[v['frames'],str(v['action'])[:200],str(v['speech'])[:90]] for k,v in lib['windows'].items() if k.split(':')[0] in scenes['picks'] and k not in pool}
 if not opts:return {'scenes':scenes,'offered':[],'picks':[]}
 msg='决定新增实际看片的1至4个窗口，以解决试剪的缺口。输出JSON含picks和why。'+compact({'缺口':act,'场次':scenes,'窗口':opts})
 added=send(f'search{idx}-windows',msg,limit=1600,validate=lambda o:picks(o,opts,4))
 sources=load_assets(added['picks']);pool.update(sources)
 for k in sources:notes[k]=source_note(k,send)
 return {'query':act,'scene_offers':list(target),'scenes':scenes,'window_offers':list(opts),'added':added['picks'],'why':added.get('why')}
def work(label):
 folder=r/label; send=caller(label); c=read(r/'common.json');ref=c['reference'];pool=read(r/'initial-pool.json');notes=read(r/'initial-notes.json');state=read(r/'common-trial.json');noms=[k for p in c['nominations'] for k in p['picks']];events=[]
 for i in range(MAX_REPLANS+1):
  menus=[fn('commit_pool','结束试拼，按当前选择与实帧证据进入正式剪辑。',{'cast':S,'reason':S})]
  if i<MAX_REPLANS and budget(label):
   menus.append(fn('recast_or_recut_trial','更改演员分配、短镜顺序或入点，再看三个位置。',{'change':S}))
   if label=='B':menus.append(fn('reopen_library','暂缓锁池。按缺口检索全库，可指定已知场次或空数组。',{'gap':S,'scenes':{'type':'array','items':S}}))
  msg='你是唯一剪辑师。比较参考意图和三段分别返回的可见人物，判断是否要调整。新搭档是否需要露脸、以何种方式呈现由你决定；准确说明证据不足。请选择一个工具。'+compact({'目标':ref,'试剪':state,'余下可试轮数':MAX_REPLANS-i,'候选场次ID':noms,'可用源':list(pool),'之前行动':[(e['tool'],e['args']) for e in events]})
  def val(n,a):
   if n=='commit_pool':assert isinstance(a['cast'],str) and isinstance(a['reason'],str)
   if n=='recast_or_recut_trial':assert a['change']
   if n=='reopen_library':assert a['gap'] and isinstance(a['scenes'],list) and all(k in lib['scenes'] for k in a['scenes'])
  if not budget(label):events.append({'tool':'budget_stop','args':{'reason':'保留正式剪辑额度'}});break
  name,act=tool(label,'decision'+str(i),msg,menus,verify=val);event={'tool':name,'args':act};events.append(event);save(folder/'decisions.json',events)
  if name=='commit_pool':break
  try:
   if name=='reopen_library':event['retrieval']=search(label,i,act,pool,notes,state,ref,noms,folder);save(folder/'decisions.json',events)
   state=trial(label,'trial'+str(i),folder/f'trial{i}',pool,notes,ref,{'previous':state,'requested':act});event['trial_sha']=state['trial_sha256']
  except RuntimeError as ex:
   if '预算' not in str(ex):raise
   event['interrupted']=str(ex);break
  save(folder/'decisions.json',events)
 if label=='B':save(folder/'pool-lock.json',{'source_ids':list(pool),'at':'after_trials','decisions':len(events)})
 assert set(read(folder/'pool-lock.json')['source_ids'])==set(pool)
 save(folder/'decisions.json',events);save(folder/'last-trial.json',state)
 inputs=folder/'input';inputs.mkdir(exist_ok=True)
 shutil.copyfile(audio,inputs/'line.m4a');save(inputs/'sources.json',pool)
 pages=sample_pages(folder/'sheets',pool)
 props={'source':{'type':'string','enum':list(pool)},'start':I,'end':I};edl=fn('submit_timeline','按顺序列出完整时间轴。end 是该刀在成片中的绝对结束帧（不含），start 是素材中的起帧。',{'cast':S,'cuts':{'type':'array','items':{'type':'object','properties':props,'required':list(props)}},'reason':S})
 context={'参考':ref,'ASR仅作定位，不清楚处以参考画面和原声为准':time_facts(),'成片总帧':total,'fps':30,'素材实看':active_state(pool,notes),'最后试剪证据':state,'决定':[(a['tool'],a['args']) for a in events]}
 def valid(n,a):edit_from_endpoints(a['cuts'],total,pool)
 msg='用固定原声剪成完整的对白片。自行决定镜头、节奏与说听视角，优先让当前发言者归属可读、换搭档看得清。优先落实通过试剪验证的关系；若改变设计请给出理由。最后一刀结束帧必须是总帧。只调用一次 submit_timeline。'+compact(context)
 _,args=tool(label,'edl',msg,[edl],pages,True,valid);rows=edit_from_endpoints(args['cuts'],total,pool)
 render(folder,rows,folder/'v0.mp4',total=total);proxy(folder/'v0.mp4',folder/'review.mp4')
 review=send('self-review','独立看自己这条带声片。按先后描述搭档、换人点、收尾两人，以及能辨认的问答归属，注明疑点和时间。'+compact(ref),[folder/'review.mp4'],limit=1800,final=True)
 keep=fn('finish','按当前版本交付，记录满意点与不足。',{'reason':S})
 name,decision=tool(label,'finish','依据实际整片观察，自主选择保留现片，或提交一份完整的替换剪辑表。写清改动证据。'+compact({'目标与素材':context,'当前时间轴':args,'整片复看':review}),[keep,edl],pages,True,lambda n,a:valid(n,a) if n=='submit_timeline' else a['reason'])
 final=folder/'v0.mp4';finalrows=rows
 if name=='submit_timeline':
  finalrows=edit_from_endpoints(decision['cuts'],total,pool);final=folder/'v1.mp4';render(folder,finalrows,final,total=total)
 result={'file':str(final),'sha256':sha(final),'cuts':finalrows,'first':args,'self_review':review,'last_action':name,'last_args':decision,'budget_tokens':sum(a['usage']['total_tokens'] for a in records(label)),'model_calls':len(records(label))}
 assert result['budget_tokens']<=MAX_TOKENS and result['model_calls']<=MAX_REQUESTS
 save(folder/'frozen.json',result);print(label,'frozen',result['budget_tokens'],name,flush=True)
if __name__=='__main__':
 prepare_common()
 with ThreadPoolExecutor(2) as ex:list(ex.map(work,['A','B']))
 save(r/'freeze.json',{k:read(r/k/'frozen.json') for k in ['A','B']})
