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


def merge_reread(parent, proposed, checks, duration):
    """Only witnessed boundaries and contained turns can change the global record."""
    from reference_understanding import validate

    ranges = blocks(checks)

    def contains(a, b):
        return any(lo - 0.04 <= a <= b <= hi + 0.04 for lo, hi in ranges)

    old = {s["id"]: s for s in parent["scenes"]}
    new = {s["id"]: s for s in proposed["scenes"]}
    merged = deepcopy(parent)
    if parent["scenes"] and proposed["scenes"]:
        for edge, fn in (("a", min), ("b", max)):
            a = fn(s[edge] for s in parent["scenes"])
            b = fn(s[edge] for s in proposed["scenes"])
            if (edge == "a" and b - a > 0.05) or (edge == "b" and a - b > 0.05):
                raise ValueError(
                    "原片已登记的起止覆盖缩短，需保留原段或把余下范围单列为未知"
                )
    for sid in old.keys() | new.keys():
        before, after = old.get(sid), new.get(sid)
        if before and after:
            for edge in ("a", "b"):
                a, b = sorted([before[edge], after[edge]])
                if b - a > 0.04 and not contains(a, b):
                    raise ValueError(
                        f"场次 {sid} 的原片边界 {a:g}..{b:g} 超出已看范围 {ranges}"
                    )
        elif not contains((before or after)["a"], (before or after)["b"]):
            raise ValueError(f"未观察的场次 {sid} 不能删除或新增")
    merged["scenes"] = []
    for after in proposed["scenes"]:
        before = old.get(after["id"])
        if before and not contains(before["a"], before["b"]):
            scene = dict(before, a=after["a"], b=after["b"])
            if after != before:
                scene["local_observations"] = [
                    {
                        "out_seconds": [max(lo, scene["a"]), min(hi, scene["b"])],
                        "evidence": after["evidence"],
                    }
                    for lo, hi in ranges
                    if lo < scene["b"] and scene["a"] < hi
                ]
        else:
            scene = dict(after)
        merged["scenes"].append(scene)
    protected = [t for t in parent["turns"] if not contains(t["a"], t["b"])]
    incoming = [t for t in proposed["turns"] if contains(t["a"], t["b"])]
    if any(
        t["a"] < p["b"] and p["a"] < t["b"] and t["scene"] == p["scene"]
        for t in incoming
        for p in protected
    ):
        raise ValueError("局部发言与范围外保留的原发言重叠")
    merged["turns"] = sorted(protected + incoming, key=lambda t: (t["a"], t["b"]))
    needed = {p for scene in merged["scenes"] for p in scene["people"]}
    needed.update(t[k] for t in incoming for k in ("speaker", "listener"))
    known = {p["id"] for p in merged["cast"]}
    merged["cast"].extend(p for p in proposed["cast"] if p["id"] in needed - known)

    # A local look can establish a narrative link for a witnessed participant. It
    # cannot silently recast people who never appear in the supplied excerpts.
    viewed = {
        p
        for s in proposed["scenes"]
        if any(lo < s["b"] and s["a"] < hi for lo, hi in ranges)
        for p in s["people"]
    }
    proposals = {r["id"]: r for r in proposed["cast"]}
    for person in merged["cast"]:
        update = proposals.get(person["id"], {})
        if person["id"] in viewed and "narrative_role" in update:
            person.update(
                narrative_role=update["narrative_role"],
                casting_evidence=update.get("casting_evidence", ""),
            )
    if any("narrative_role" in p for p in merged["cast"]):
        from reference_understanding import check_narrative_cast

        check_narrative_cast(merged)
    merged["checks"] = proposed["checks"]
    strict = all("mode" in row for row in parent["scenes"] + parent["turns"])
    validate(merged, "structured", duration, require_modes=strict)
    return merged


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
