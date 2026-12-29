"""Status and control of background host jobs and sub-agents for long tasks."""
import json
import re
from itertools import islice
from types import SimpleNamespace

HOST_OUTPUT_PAGE_BYTES = 8192


def job_status_tool(jobs=None, *, owner=False, subagent=False, task_control=False):
    host = subagent or getattr(jobs, 'host_jobs', None) is not None
    actions = ['status'] if subagent else ['status', 'detail']
    props = {'action': {'type': 'string', 'enum': actions}, 'offset': {'type': 'integer', 'minimum': 0}}
    schema = {'type': 'object', 'properties': props, 'additionalProperties': False}
    description = 'Task status and receipts. For detail (task or subagent result) and list, pass next_offset as offset to continue.'
    if not owner and not subagent:
        props['wake'] = {'type': 'boolean', 'description': 'With detail, read current autonomous wake receipts.'}
    if subs := getattr(jobs, 'subagents', None):
        props['wait_seconds'] = {'type': 'integer', 'minimum': 0, 'maximum': 30, 'description': 'Subagent status only.'}
    if host or subs:
        if owner or (task_control and subs):
            actions.extend(('stop', 'list'))
            if not owner:
                description += ' List and stop only subagents of this task.'
        elif subagent:
            actions.append('stop')
        if host:
            actions.append('output')
        props['job_id'] = {'type': 'string'}
        description += ' For jobs or subagents use job_id.'
        if host:
            props.update(stream={'type': 'string', 'enum': ['stdout', 'stderr']},
                         max_bytes={'type': 'integer', 'minimum': 4, 'maximum': HOST_OUTPUT_PAGE_BYTES})
        if subagent:
            schema['required'] = ['job_id']
            description = 'Check, stop or read output of your own background host job.'
    return SimpleNamespace(name='quest_check', description=description, inputSchema=schema)


def task_jobs(jobs, task_id):
    return [{k: row[k] for k in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs') if k in row}
            for manager in (getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)) if manager
            for row in manager.snapshot(task_id=task_id)]


def is_live_job_poll(name, args, result):
    if (name != 'quest_check' or not isinstance(args, dict) or not args.get('job_id')
            or args.get('action', 'status') not in ('status', 'output') or not isinstance(result, str)):
        return False
    try:
        row = json.loads(result)
    except ValueError:
        return False
    return isinstance(row, dict) and args['job_id'] in (row.get('job_id'), row.get('subagent_id')) and row.get('status') in ('running', 'stopping')


def retained_output_hint(raw):
    try:
        output = json.loads(raw)
    except (TypeError, ValueError):
        return 'Foreground output is not retained.' if raw.startswith('cwd: ') else ''
    if isinstance(output, dict) and re.fullmatch(r'sub-[0-9a-f]{16}', str(output.get('job_id', ''))):
        return f"Reread with quest_check(action=detail, job_id={output['job_id']}, offset={output.get('offset', 0)})."
    if not isinstance(output, dict) or not re.fullmatch(r'host-[0-9a-f]{16}', str(output.get('job_id', ''))):
        return ''
    job = output['job_id']
    if (stream := output.get('stream')) in ('stdout', 'stderr') and type(offset := output.get('offset')) is int:
        if output.get('retained') is False and output.get('status') not in ('submitted', 'running', 'stopping'):
            return f'No {stream} log was retained for job_id={job}.'
        return f'Reread with quest_check(action=output, job_id={job}, stream={stream}, offset={offset}).'
    return f'Check job_id={job} with quest_check for status and retained output.'


def job_control(jobs, args, *, owner=False, task_id=None, should_stop=None):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    job_id, action = args.get('job_id', ''), args.get('action', 'status')
    if action == 'list' and args.keys() <= {'action', 'offset'} and (owner or (subs and task_id)) and (host or subs):
        offset = args.get('offset', 0)
        if type(offset) is not int or offset < 0:
            return 'Invalid list offset.', '被拒绝', 'job'
        records = (r for manager in (host if owner else None, subs) if manager
                   for r in manager.records(None if owner else task_id))
        rows = [{k: r[k] for k in ('job_id', 'label', 'status', 'started_at', 'cwd') if k in r}
                for r in islice(records, offset, offset + 25)]
        page = {'jobs': rows[:24], 'next_offset': offset + 24 if len(rows) > 24 else None}
        return json.dumps(page, ensure_ascii=False), '成功', 'background jobs'
    if isinstance(job_id, str):
        if subs and job_id.startswith('sub-'):
            return subs.control({**args, 'action': action}, owner=owner, task_control=bool(task_id), should_stop=should_stop)
        if host and job_id.startswith('host-'):
            return host.control(args, owner=owner)
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
