"""User-operated adapter for the Garden Wake Bridge v1 command injector."""
import argparse
import json
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path


def deliver(endpoint_file, role_id, event):
    if not isinstance(role_id, str) or not role_id:
        raise ValueError('A target role ID is required.')
    if (not isinstance(event, dict) or type(event.get('version')) is not int or event['version'] != 1
            or event.get('type') != 'garden_wake' or event.get('reason') != 'game_turn_required'
            or not isinstance(event.get('message'), str)):
        raise ValueError('Unsupported Garden wake envelope.')
    endpoint = json.loads(Path(endpoint_file).read_text(encoding='utf-8'))
    if endpoint.get('role_id') != role_id:
        raise ValueError('The local endpoint belongs to a different role.')
    port, token = endpoint['port'], endpoint['token']
    if type(port) is not int or not 0 < port < 65536 or not isinstance(token, str) or not token:
        raise ValueError('Invalid local VEIL endpoint.')
    headers = {'X-Token': token, 'Content-Type': 'application/json'}
    conn = HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('GET', '/api/health', headers=headers)
        response = conn.getresponse()
        health = json.loads(response.read(8192))
        if response.status != 200 or health.get('role_id') != role_id or not health.get('ready') or health.get('stopping') or health.get('stopped'):
            raise ValueError('The selected VEIL role is not ready.')
        conn.request('POST', '/api/garden/wake', body=json.dumps({'role_id': role_id, 'reason': event['reason']}), headers=headers)
        response = conn.getresponse()
        accepted = json.loads(response.read(8192))
        if response.status != 202 or accepted.get('accepted') is not True:
            raise ValueError('The selected VEIL role did not accept the Garden wake hint.')
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True, type=Path)
    parser.add_argument('--role', required=True)
    args = parser.parse_args()
    try:
        deliver(args.endpoint, args.role, json.loads(sys.stdin.buffer.readline(16385)))
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        # Never print untrusted data or endpoint credentials.
        print('Garden wake not accepted: check selected role, local endpoint and wake settings.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
