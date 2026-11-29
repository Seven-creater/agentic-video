"""Summarize measured work across launches, including an interrupted launch."""

import json
from collections import Counter


def summarize(session):
    tokens, tools, speech_usage = Counter(), Counter(), Counter()
    seen, spans = set(), []
    times = []
    for file in sorted(session.root.glob('agent-*.jsonl')):
        for line in file.read_text(errors='replace').splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            part = event.get('part') or {}
            if event.get('timestamp'):
                times.append(event['timestamp'])
            ident = part.get('id')
            if not ident or ident in seen:
                continue
            seen.add(ident)
            if event.get('type') == 'step_finish':
                counts = part.get('tokens') or {}
                tokens.update({k: v for k, v in counts.items() if type(v) is int})
                tokens.update(
                    {
                        'cache_' + k: v
                        for k, v in counts.get('cache', {}).items()
                        if type(v) is int
                    }
                )
            if event.get('type') == 'tool_use':
                state = part.get('state') or {}
                spans.append(
                    dict(
                        session_id=part.get('sessionID'),
                        message_id=part.get('messageID'),
                        call_id=part.get('callID'),
                        tool=part.get('tool'),
                        **(state.get('time') or {}),
                    )
                )
    for tool, status, count in session.db.execute(
        'SELECT tool,status,count(*) FROM events GROUP BY tool,status'
    ):
        tools[f'{tool}.{status}'] = count
    presets = list((session.root / 'voices').glob('preset_voices/*/state.json'))
    for file in presets:
        receipt = json.loads(file.read_text())
        speech_usage.update(
            {
                k: v
                for k, v in receipt.get('usage', {}).items()
                if type(v) in (int, float)
            }
        )
    clones = list((session.root / 'voices').glob('speech_*.json'))
    return {
        'attempts': session.get('attempt'),
        'tools': dict(tools),
        'agent_tokens': dict(tokens),
        'tool_spans': spans,
        'elapsed_between_first_last_agent_event_s': round(
            (max(times) - min(times)) / 1000, 2
        )
        if times
        else None,
        'vision_submitted': len(
            list((session.root / 'vision').glob('*/submitted.json'))
        ),
        'vision_received': len(list((session.root / 'vision').glob('*/received.json'))),
        'tts_receipts': len(presets) + len(clones),
        'tts_reported_usage': dict(speech_usage),
        'tts_billed_amount': None,
    }
