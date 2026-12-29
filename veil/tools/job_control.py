"""Status and control of background host jobs and sub-agents for long tasks."""
import json
import re
from types import SimpleNamespace

HOST_OUTPUT_PAGE_BYTES = 8192


def job_status_tool(jobs=None, *, owner=False, subagent=False, task_control=False):
    host = subagent or getattr(jobs, 'host_jobs', None) is not None
    actions = ['status'] if subagent else ['status', 'detail']
    props = {'action': {'type': 'string', 'enum': actions}, 'offset': {'type': 'integer', 'minimum': 0}}
    schema = {'type': 'object', 'properties': props, 'additionalProperties': False}
    description = 'Task status and receipts. For detail, pass next_offset as offset to continue.'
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


def _jobs(jobs):
    for key in ('host_jobs', 'subagents'):
        if manager := getattr(jobs, key, None):
            yield from manager.snapshot()


def task_jobs(jobs, task_id):
    return [{k: row[k] for k in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs') if k in row}
            for row in _jobs(jobs) if row.get('execution_task_id') == task_id]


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
    if action == 'list' and set(args) == {'action'} and (owner or (subs and task_id)) and (host or subs):
        jobs_in_scope = _jobs(jobs) if owner else (r for r in subs.snapshot() if r.get('execution_task_id') == task_id)
        rows = [{k: r[k] for k in ('job_id', 'label', 'status', 'started_at', 'cwd') if k in r} for r in jobs_in_scope]
        return json.dumps(rows, ensure_ascii=False), '成功', 'background jobs'
    if isinstance(job_id, str):
        if subs and job_id.startswith('sub-'):
            return subs.control({**args, 'action': action}, owner=owner, task_control=bool(task_id), should_stop=should_stop)
        if host and job_id.startswith('host-'):
            return host.control(args, owner=owner)
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
