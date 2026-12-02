"""Generate candidate editing procedures from reviewed feedback. Print a publishable packet."""

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from omni_story.agent.experience import STAGES, validate
from omni_story.library.contracts import parse_model_json
from omni_story.library.media import sha256_file
from omni_story.library.opencode_provider import opencode_configuration

INSTRUCTION = (
    '你维护动画剪辑 Agent。形成两个待盲测的候选 Skill，一个给定主场(scene)，一个给选对白段(dialogue)。'
    '每个包含2到3步，每步是可调用工具 search、scene、audition 或 decide 之一和一句简短指令。'
    'audition 可查看最多三个实际连续取段的无声拼接；decide 保存选择、依据与缺口。'
    '只输出 JSON，各阶段包含稳定的通用过程名 name（小写英文）、适用线索和步骤，如 {"scene":{"name":"cover-cast","cues":["素材不足"],"steps":[{"tool":"search","action":"..."}]},"dialogue":{"cues":[...],"steps":[...]}}。'
    '必须泛化到其他题材，不写具体角色、片名、素材编号或绝对优先的镜头。以下是训练反馈与实测：'
)


def candidate_rows(answer):
    if set(answer) != set(STAGES):
        raise ValueError('须分别提供定场和对白 Skill')
    records = []
    for stage in STAGES:
        row = {
            "id": f"procedure.{stage}",
            "kind": "skill",
            "stage": stage,
            "track": "candidate",
            "steps": answer[stage]
            if isinstance(answer[stage], list)
            else answer[stage]["steps"],
        }
        if isinstance(answer[stage], dict):
            name = answer[stage].get("name")
            if name:
                row["id"] = f"procedure.{stage}.{name}"
            row['cues'] = answer[stage]['cues']
        validate(row)
        records.append(row)
    return records


def propose(server, feedback):
    settings = json.loads(server.read_text())
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        cfg = opencode_configuration(settings['mcp_package_root'], folder)
        permission = {'*': 'deny'}
        cfg.update(
            mcp={},
            permission=permission,
            agent={
                'editor': {
                    'mode': 'primary',
                    'description': 'Video editor',
                    'steps': 2,
                    'prompt': '你负责从有限的动画素材库中挑画面改编故事。根据用户输入回答，只输出指定的 JSON。',
                    'permission': permission,
                }
            },
        )
        env = dict(
            os.environ,
            OPENCODE_CONFIG_CONTENT=json.dumps(cfg),
            XDG_DATA_HOME=str(folder / 'state'),
        )
        if not env.get('Z_AI_API_KEY'):
            env['Z_AI_API_KEY'] = json.loads(
                server.with_name('credentials.json').read_text()
            )['Z_AI_API_KEY']
        prompt = INSTRUCTION + feedback
        reply = subprocess.run(
            [
                settings['opencode_executable'],
                'run',
                '--pure',
                '--format',
                'json',
                '--agent',
                'editor',
                '--model',
                cfg['model'],
                prompt,
            ],
            cwd=folder,
            env=env,
            capture_output=True,
            timeout=240,
            check=True,
        )
    parts = []
    for line in reply.stdout.decode().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get('type') == 'text':
            parts.append(event['part']['text'])
    return cfg['model'], prompt, candidate_rows(parse_model_json(''.join(parts)))


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--server', type=Path, required=True)
    p.add_argument('--library', type=Path, required=True)
    p.add_argument(
        '--feedback',
        type=Path,
        required=True,
        help='经核验的训练反馈纯文本，不含评测片标签',
    )
    p.add_argument('--evidence', type=Path, required=True, help='复核依据原件')
    a = p.parse_args()
    feedback = a.feedback.read_text().strip()
    if not 0 < len(feedback) <= 8000:
        p.error('反馈须在 1 到 8000 字之间')
    model, prompt, records = propose(a.server, feedback)
    print(
        json.dumps(
            {
                'model': model,
                'prompt': prompt,
                'feedback_sha256': sha256_file(a.feedback),
                'library_sha256': sha256_file(a.library / 'scene_pick/scenes.json'),
                'evidence_sha256': sha256_file(a.evidence),
                'records': records,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
