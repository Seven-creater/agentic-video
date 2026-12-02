"""Replay cast reviews on a frozen cut, audio and candidate pool in a separate run."""

import argparse
import json
import sqlite3
from pathlib import Path

from omni_story.agent.session import Session
from omni_story.agent.tools import Tools
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json


def evaluate(source, output, changes, windows):
    source = source.resolve(strict=True)
    output = output.resolve()
    if source == output or source in output.parents or output in source.parents:
        raise ValueError('source and evaluation directories must be separate')
    db = sqlite3.connect((source / 'session.sqlite').as_uri() + '?mode=ro', uri=True)
    try:
        state = {
            k: json.loads(v) for k, v in db.execute('SELECT name,value FROM state')
        }
    finally:
        db.close()
    preview = state['preview']
    if state['final']['sha256'] != sha256_file(state['final']['path']) or preview[
        'preview_sha256'
    ] != sha256_file(preview['preview']):
        raise ValueError('archived input no longer matches its receipt')
    with Session(output) as session, session.lock('editor', blocking=False):
        configuration = {
            'film_sha256': state['final']['sha256'],
            'changes': changes,
            'windows': windows,
        }
        if session.get('case') not in (None, configuration):
            raise ValueError('use a fresh output directory for a different case')
        with session.db:
            session.put('case', configuration)
            for key in (
                'manifest',
                'story_evidence',
                'selection',
                'edit',
                'speech',
                'preview',
            ):
                session.put(key, state[key])
        tools = Tools(session)
        if changes:
            patch_rows = []
            for number, replacement in changes.items():
                if not isinstance(replacement, dict) or set(replacement) - {
                    'shots',
                    'offsets',
                    'focus',
                }:
                    raise ValueError('only picture choices may change')
                if any(
                    k not in state['selection'] for k in replacement.get('shots', [])
                ):
                    raise ValueError('shot outside frozen original selection')
                patch_rows.append({'line': int(number), **replacement})
            tools.call('recut', {'changes': patch_rows})
            for key, shot in session.get('selection').items():
                frozen = state['selection'][key]
                if any(
                    shot[k] != frozen[k] for k in ('shot', 'source_sha', 'start', 'end')
                ):
                    raise ValueError(
                        f'catalog no longer resolves {key} to its frozen source range'
                    )
            tools.call('preview', {})
        report = {'case': configuration, 'film': session.get('preview'), 'reviews': []}
        for first, last in windows:
            # Keep the same visual question for both films, even if the new edit declares its intent.
            result = tools.call(
                'review_cast',
                {'start_line': first, 'end_line': last, 'include_focus': False},
            )
            report['reviews'].append(result)
            write_json(output / 'review_results.json', report)
            print(f'{first}-{last} reviewed', flush=True)
        return report


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source-run', required=True, type=Path)
    p.add_argument('--out', required=True, type=Path)
    p.add_argument('--changes', type=Path)
    p.add_argument('--windows', required=True, help='e.g. 1-2,3-6')
    args = p.parse_args()
    windows = [list(map(int, w.split('-'))) for w in args.windows.split(',')]
    evaluate(
        args.source_run,
        args.out,
        json.loads(args.changes.read_text()) if args.changes else {},
        windows,
    )
