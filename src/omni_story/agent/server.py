"""MCP stdio endpoint for OpenCode. stdout is reserved for JSON-RPC."""

import json
import sys
from pathlib import Path

from omni_story.agent.session import Session, encode


def serve(stream, output, tools):
    for line in stream:
        identifier = None
        try:
            request = json.loads(line)
            identifier = request.get('id')
            if identifier is None:
                continue
            method = request.get('method')
            if method == 'initialize':
                version = request.get('params', {}).get('protocolVersion')
                result = {
                    'protocolVersion': version
                    if version
                    in ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
                    else '2025-06-18',
                    'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'film-editor', 'version': '1'},
                }
            elif method == 'tools/list':
                result = {'tools': tools.descriptions()}
            elif method == 'ping':
                result = {}
            elif method == 'tools/call':
                params = request['params']
                try:
                    value = tools.call(params['name'], params.get('arguments', {}))
                    result = {'content': [{'type': 'text', 'text': encode(value)}]}
                except Exception as error:  # noqa: BLE001 -- report tool failures without dropping the transport.
                    result = {
                        'isError': True,
                        'content': [
                            {
                                'type': 'text',
                                'text': encode(
                                    {
                                        'type': type(error).__name__,
                                        'message': str(error)[:1400],
                                    }
                                ),
                            }
                        ],
                    }
            else:
                raise LookupError(method)
            reply = {'result': result}
        except (ValueError, LookupError, TypeError, AttributeError) as error:
            reply = {
                'error': {
                    'code': -32601 if isinstance(error, LookupError) else -32600,
                    'message': str(error)[:500],
                }
            }
        output.write(encode(dict(reply, jsonrpc='2.0', id=identifier)) + '\n')
        output.flush()


def main():
    from .tools import Tools

    with Session(Path(sys.argv[1])) as session:
        serve(sys.stdin, sys.stdout, Tools(session))


if __name__ == '__main__':
    main()
