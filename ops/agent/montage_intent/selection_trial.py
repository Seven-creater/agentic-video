"""Render three proposed story beats and read each actual excerpt before a pool decision."""
from media_tools import FPS, checked, ff, inspect, save, sha


def trial_cuts(proposal, sources):
    roles = proposal.get('cast')
    anchors = proposal.get('anchors')
    if not isinstance(roles, str) or not roles.strip():
        raise ValueError('请说明拟用角色的外观和剧情身份')
    if not isinstance(anchors, list) or len(anchors) != 3:
        raise ValueError('请按顺序提交开场、交接、结尾三个短镜头')
    cuts = []
    for row in anchors:
        if not isinstance(row, dict) or not isinstance(row.get('beat'), str) or not row['beat'].strip():
            raise ValueError('每处需要一句叙事用途')
        length = row.get('frames')
        if type(length) is not int or not 1 <= length <= 2 * FPS:
            raise ValueError(f'每段应为1到{2*FPS}帧')
        cuts.append(checked([row], length, sources)[0])
    return cuts


def observe_trial(folder, proposal, sources, observe):
    cuts = trial_cuts(proposal, sources)
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for n, cut in enumerate(cuts):
        path = folder / f'part{n}.mp4'
        a = cut['start']
        ff('-i', sources[cut['source']]['path'], '-vf',
           f'trim=start_frame={a}:end_frame={a+cut["frames"]},setpts=PTS-STARTPTS,scale=640:360',
           '-an','-c:v','libx264','-crf',18,'-threads',2,path)
        if int(inspect(path)[0]['nb_frames']) != cut['frames']:
            raise ValueError('试剪片段与源帧范围不一致')
        prompt = ('只观察这一个短片。按外观说实际可见几个人、各在哪一侧、谁面向谁，'
                  '哪些人只露背影；看不清写未知。不要猜故事或身份。100字内输出 JSON 含 visible。')
        observation = observe(n, prompt, path)
        rows.append(dict(cut=cut, evidence=observation, media_sha256=sha(path)))
    listing = folder / 'parts.txt'
    listing.write_text(''.join(f"file 'part{n}.mp4'\n" for n in range(len(rows))))
    ff('-f','concat','-safe',0,'-i',listing,'-c:v','copy','-an',folder/'trial.mp4')
    if int(inspect(folder/'trial.mp4')[0]['nb_frames']) != sum(c['frames'] for c in cuts):
        raise ValueError('试剪组合长度不一致')
    record = {'proposal':proposal,'observations':rows,'trial_sha256':sha(folder/'trial.mp4')}
    save(folder/'receipt.json',record)
    return record


def edit_from_endpoints(rows, total, sources):
    if not isinstance(rows, list) or not rows:
        raise ValueError('时间线为空')
    pos = 0
    result = []
    for row in rows:
        end = row['end']
        if type(end) is not int or not pos < end <= total:
            raise ValueError(f'成片结束帧应在({pos},{total}]内')
        cut = {'source':row['source'],'start':row['start'],'frames':end-pos}
        result.extend(checked([cut],end-pos,sources))
        pos = end
    return checked(result,total,sources)
