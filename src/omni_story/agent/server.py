"""MCP stdio endpoint. Catalog reads have their own worker; edits retain FIFO order."""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Full, Queue
from threading import Lock

from .session import CATALOG_TOOLS, Session, encode
from .tools import Tools


def reply(request, tools, received_at):
    identifier = request.get('id')
    method = request.get('method')
    params = request.get('params', {})
    if method == 'initialize':
        version = params.get('protocolVersion')
        result = {
            'protocolVersion': version
            if version in ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
            else '2025-06-18',
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'film-editor', 'version': '1'},
        }
    elif method == 'tools/list':
        result = {'tools': tools.descriptions()}
    elif method == 'ping':
        result = {}
    elif method == 'tools/call':
        try:
            action_id = (params.get('_meta') or {}).get('action_id')
            kwargs = {'action_id': action_id} if action_id is not None else {}
            value = tools.call(params['name'], params.get('arguments', {}), received_at, **kwargs)
            result = {'content': [{'type': 'text', 'text': encode(value)}]}
        except Exception as error:  # noqa: BLE001 -- deliver tool failures without closing the transport.
            result = {
                'isError': True,
                'content': [
                    {
                        'type': 'text',
                        'text': encode(
                            {'type': type(error).__name__, 'message': str(error)[:1400], 'issues': getattr(error,'issues',[])}
                        ),
                    }
                ],
            }
    else:
        return {
            'id': identifier,
            'error': {'code': -32601, 'message': str(method)[:500]},
        }
    return {'id': identifier, 'result': result}


def serve(stream, output, tools):
    catalog, edits = Queue(maxsize=32), Queue(maxsize=32)
    writer = Lock()

    def send(message):
        with writer:
            output.write(encode(dict(jsonrpc='2.0', **message)) + '\n')
            output.flush()

    def worker(queue):
        # SQLite connections and the in-memory footage index belong to one worker.
        with Session(tools.s.root) as session:
            local = Tools(session)
            for req, received in iter(queue.get, None):
                try:
                    response = reply(req, local, received)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    response = {
                        'id': req.get('id'),
                        'error': {'code': -32600, 'message': str(exc)[:500]},
                    }
                send(response)

    with ThreadPoolExecutor(max_workers=2) as workers:
        running = {q: workers.submit(worker, q) for q in (edits, catalog)}

        def enqueue(queue, item):
            while not running[queue].done():
                try:
                    queue.put(item, timeout=0.25)
                    return
                except Full:
                    continue
            running[queue].result()

        try:
            for line in stream:
                received = time.time()
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise TypeError('expected an object')
                    if req.get('id') is None:
                        continue
                    params = req.get('params')
                    route = (
                        catalog
                        if (
                            req.get('method') == 'tools/call'
                            and isinstance(params, dict)
                            and params.get('name') in CATALOG_TOOLS
                        )
                        else edits
                    )
                    enqueue(route, (req, received))
                except (TypeError, ValueError) as exc:
                    send(
                        {
                            'id': None,
                            'error': {'code': -32600, 'message': str(exc)[:500]},
                        }
                    )
        finally:
            for q, task in running.items():
                if not task.done():
                    enqueue(q, None)
        for task in running.values():
            task.result()


def main():
    with Session(Path(sys.argv[1])) as session:
        serve(sys.stdin, sys.stdout, Tools(session))


if __name__ == '__main__':
    main()
