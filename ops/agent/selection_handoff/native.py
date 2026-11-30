from run import root,gateway,read,save
import json
from concurrent.futures import ThreadPoolExecutor
def one(group):
    loc=root/'23'/group
    allowed=read(loc/'offered.json')
    tag=f'seltransfer-n30-r1-23-{group}-windows'
    original=read(root/'ledger'/tag/'request.json')['prompt']
    prompt=original.split('。交给后续剪辑最多4个完整窗口')[0]+'。按拟使用顺序选1到4个完整窗口，考虑同一角色连续、前后对话对象可区分。现在直接调用 commit_windows，只提交窗口编号。'
    spec={'type':'function','function':{'name':'commit_windows','description':'提交剪辑师决定的有序原窗编号供后续实看片。','parameters':{'type':'object','properties':{'ids':{'type':'array','items':{'type':'string','enum':allowed},'minItems':1,'maxItems':4,'uniqueItems':True}},'required':['ids']}}}
    out=gateway.call(tag+'-native','glm',prompt,tools=[spec],limit=2300)
    calls=out['choices'][0]['message'].get('tool_calls') or []
    try:
        if len(calls)!=1 or calls[0]['function']['name']!='commit_windows':raise ValueError('未收到一次合法原生工具选择')
        ids=json.loads(calls[0]['function']['arguments'])['ids']
        if not isinstance(ids,list) or not 1<=len(ids)<=4 or len(ids)!=len(set(ids)) or set(ids)-set(allowed):raise ValueError('无效编号或数量')
    except (ValueError,TypeError,KeyError) as e:
        save(loc/'native-failure.json',{'error':str(e)});return
    save(loc/'native-windows.json',{'picks':[{'id':i} for i in ids],'function':'commit_windows','executed':True})
if __name__=='__main__':
    save(root/'native-protocol.json',{'film':'23','inputs':'同一份选窗输入至目录末尾，各用原菜单；动作输出缩为原生函数仅提交1～4个真实编号。','groups':['A','B'],'limit':2300,'attempts':1,'status':'原比较不替换；此为事后接口诊断。已变更调用方式、字段要求、尾部提示、可枚举ID。'})
    with ThreadPoolExecutor(2) as ex:list(ex.map(one,'AB'))
