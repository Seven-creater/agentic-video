"""Apply a local dialogue reread only within the observed source-time ranges."""
from copy import deepcopy
from reference_understanding import compact, check_interval, TOKEN_LIMIT
from media_tools import read, save
from model_request import Gateway
import json
from pathlib import Path
import argparse


def blocks(checks):
    merged = []
    for check in sorted(checks,key=lambda x:x['a']):
        if merged and check['a'] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], check['b'])
        else:
            merged.append([check['a'],check['b']])
    return merged


def within(t, span):
    return span[0] <= t['a'] and t['b'] <= span[1]


def apply(parent, ranges, changes, duration):
    if len(changes) != len(ranges):
        raise ValueError('每个区间需要提交一次决定')
    cast = {x['id'] for x in parent['cast']} | {'?'}
    scenes = {x['id']:x for x in parent['scenes']}
    turns = list(parent['turns'])
    for i,(span,op) in enumerate(zip(ranges,changes)):
        if op['block'] != i or op['decision'] not in ('keep','replace'):
            raise ValueError('区间编号或操作无效')
        if op['decision']=='keep':
            if op.get('turns'):
                raise ValueError('keep 不带替换项')
            continue
        new=op['turns']
        if not isinstance(new,list) or not new or not str(op.get('why','')).strip():
            raise ValueError('replace 需要区间内的新记录和证据')
        protected=[v for v in turns if not within(v,span)]
        identities = {}
        for row in new:
            check_interval(row,duration)
            if not within(row,span):
                raise ValueError(f'仅可提交源秒区间 {span} 内的发言')
            if row.get('speaker') not in cast or row.get('listener') not in cast or row.get('scene') not in scenes:
                raise ValueError('角色或场次引用无效')
            if any(not isinstance(row.get(k),str) or not row[k].strip() for k in ('text','evidence')):
                raise ValueError('缺发言或来源说明')
            ident=(row['a'],row['b'],row['scene'],row['text'].strip())
            cast_pair=(row['speaker'],row['listener'])
            if ident in identities:
                raise ValueError(f'同一句同一区间重复或归属冲突 {ident}。不确定用 ? 并保留候选于 evidence；真实合说在同一条 evidence 标明。')
            identities[ident]=cast_pair
            if any(v['a']<row['b'] and row['a']<v['b'] for v in protected):
                raise ValueError('新发言覆盖了横跨边界的受保护原记录，可选 keep')
        turns=protected+new
    result=deepcopy(parent)
    result['turns']=sorted(turns,key=lambda v:(v['a'],v['b']))
    return result


def run(root,folder,key):
    cfg=read(folder/'input.json');parent=read(folder/'structured-first.json')
    if not parent['accepted']:
        return
    p=parent['record'];ranges=blocks(p['checks'])
    if not ranges:
        save(folder/'scoped-local.json',{'accepted':True,'record':p,'reused':True});return
    clips=[folder/f'local-{i}.mp4' for i in range(len(p['checks']))]
    gw=Gateway(root);gw.set_budget(key+'-scoped',2,60000);err=''
    prompt=('逐段回看。附件的各自第0秒是下面表里的源a秒；短片只代表长片这些区间。'
            '只核对这些区间内的对白；其余内容由宿主保留。根据字幕、前后动作、声画注明实际说者、听者或?，'
            '缺证据勿硬改。输出 {"changes":[{"block":0,"decision":"keep","turns":[],"why":"..."},'
            '{"block":1,"decision":"replace","turns":[{"a":绝对源秒,"b":绝对源秒,"text":"...",'
            '"speaker":"已有id或?","listener":"已有id或?","scene":"已有id","evidence":"..."}],"why":"..."}]}。'
            '按实际可编辑blocks的数量和次序决定，每个block内replace时列出该范围的全部发言，可拆分。'
            '不要使用示例编号推断范围。'+compact({'duration':cfg['duration'],'asr':cfg['asr'],'parent':p,'blocks':ranges,'clips':p['checks']}))
    for n in range(2):
        ans=gw.call(key+'-scoped'+('-format' if n else ''),'glm',prompt+err,clips,limit=TOKEN_LIMIT)
        try:
            from omni_story.agent.tool_contract import parse_record
            ops=parse_record(ans['choices'][0])['changes']
            final=apply(p,ranges,ops,cfg['duration'])
            save(folder/'scoped-local.json',{'accepted':True,'record':final,'actions':ops,'ranges':ranges});return
        except (ValueError,KeyError,TypeError,AttributeError) as exc:
            err=' 本次没有执行，原草稿='+str(ans['choices'][0]['message'].get('content') or '')+' 错误='+str(exc)
    save(folder/'scoped-local.json',{'accepted':False,'fallback_to_first':True,'record':p,'error':err,'ranges':ranges})


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root',type=Path);cli.add_argument('input_folder',type=Path);cli.add_argument('key')
    a=cli.parse_args();run(a.root,a.input_folder,a.key)
