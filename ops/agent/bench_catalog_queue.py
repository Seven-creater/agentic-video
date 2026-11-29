"""Time MCP search behind a slow look. Only duration and the vision provider are stubbed."""

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Timer

from omni_story.agent.session import Session


def serve(directory, delay):
    from unittest.mock import patch

    from omni_story.agent import media, server

    def slow_view(*args):
        (directory / 'view_started').touch()
        time.sleep(delay)
        return {'observation': 'test observation', 'observation_id': 'a' * 64}

    sys.argv = ['film-server', str(directory)]
    with (
        patch.object(media, 'view', slow_view),
        patch.object(media, 'duration', return_value=2),
    ):
        server.main()


def trial(directory, delay):
    directory.mkdir()
    library = directory / 'scene_pick'
    library.mkdir()
    (library / 'scenes.json').write_text(
        json.dumps(
            {
                'scenes': [
                    {'scene_id': 's001', 'record': '两人对话', 'characters': ['A', 'B']}
                ]
            }
        )
    )
    config = directory / 'config.json'
    config.write_text('{}')
    with Session(directory) as session, session.db:
        session.put(
            'manifest',
            {'library': str(directory), 'server': str(config), 'reference': 'test.mp4'},
        )

    with subprocess.Popen(
        [sys.executable, __file__, '--worker', str(directory), '--delay', str(delay)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:

        def call(identifier, name, arguments):
            child.stdin.write(
                json.dumps(
                    {
                        'id': identifier,
                        'method': 'tools/call',
                        'params': {'name': name, 'arguments': arguments},
                    }
                )
                + '\n'
            )
            child.stdin.flush()

        watchdog = Timer(max(15, delay + 10), child.kill)
        watchdog.start()
        try:
            call(1, 'look', {'target': 'reference', 'question': '谁在场'})
            deadline = time.monotonic() + 10
            while not (directory / 'view_started').exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('vision fixture did not start')
                time.sleep(0.001)
            started = time.monotonic()
            call(2, 'search', {'query': '两人对话'})
            child.stdin.close()
            order = []
            for line in child.stdout:
                result = json.loads(line)
                assert not result['result'].get('isError'), result
                order.append(result['id'])
                if result['id'] == 2:
                    elapsed = time.monotonic() - started
                    assert (
                        json.loads(result['result']['content'][0]['text'])[0]['scene']
                        == 's001'
                    )
            assert sorted(order) == [1, 2] and child.wait(timeout=10) == 0
        finally:
            watchdog.cancel()
            if child.poll() is None:
                child.kill()
    with Session(directory) as session:
        statuses = session.db.execute('SELECT status FROM events').fetchall()
        assert statuses == [('done',), ('done',)], statuses
    return {
        'search_ms': round(elapsed * 1000, 2),
        'search_returned_first': order[0] == 2,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--delay', type=float, default=0.5)
    parser.add_argument('--repeats', type=int, default=9)
    parser.add_argument('--worker', type=Path)
    args = parser.parse_args()
    if args.worker:
        serve(args.worker, args.delay)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            runs = [trial(Path(tmp) / str(i), args.delay) for i in range(args.repeats)]
        print(
            json.dumps(
                {
                    'injected_delay_ms': args.delay * 1000,
                    'runs': runs,
                    'median_search_ms': statistics.median(r['search_ms'] for r in runs),
                },
                indent=2,
            )
        )
