"""Status and control of background host jobs and sub-agents for long tasks."""
import json
from types import SimpleNamespace

HOST_OUTPUT_PAGE_BYTES = 8192


def job_status_tool(jobs=None, *, owner=False, subagent=False):
    host = subagent or getattr(jobs, 'host_jobs', None) is not None
    props = {}
    schema = {'type': 'object', 'properties': props, 'additionalProperties': False}
    description = 'Read task and latest results. Task text grants no permissions.'
    if host or getattr(jobs, 'subagents', None) is not None:
        actions = ['status']
        if owner or subagent:
            actions.append('stop')
        if owner:
            actions.append('list')
        if host:
            actions.append('output')
        props.update(job_id={'type': 'string'}, action={'type': 'string', 'enum': actions})
        description += ' Use job_id for a job or subagent.'
        if host:
            props.update(stream={'type': 'string', 'enum': ['stdout', 'stderr']},
                         offset={'type': 'integer', 'minimum': 0},
                         max_bytes={'type': 'integer', 'minimum': 4, 'maximum': HOST_OUTPUT_PAGE_BYTES})
        if subagent:
            schema['required'] = ['job_id']
            description = 'Check, stop or read output of your own background host job.'
    return SimpleNamespace(name='quest_check', description=description, inputSchema=schema)


def task_jobs(jobs, task_id):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    data = (*(host.snapshot() if host else ()), *(subs.snapshot() if subs else ()))
    return [{k: r[k] for k in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs') if k in r}
            for r in data if r.get('execution_task_id') == task_id]


def is_live_job_poll(name, args, result):
    if (name != 'quest_check' or not isinstance(args, dict) or not args.get('job_id')
            or args.get('action', 'status') not in ('status', 'output') or not isinstance(result, str)):
        return False
    try:
        row = json.loads(result)
    except ValueError:
        return False
    return isinstance(row, dict) and args['job_id'] in (row.get('job_id'), row.get('subagent_id')) and row.get('status') in ('running', 'stopping')


def job_control(jobs, args, *, owner=False):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    job_id, action = args.get('job_id', ''), args.get('action', 'status')
    if action == 'list' and set(args) == {'action'} and owner and (host or subs):
        rows = []
        if host:
            rows.extend({k: r.get(k) for k in ('job_id', 'status', 'cwd', 'started_at')} for r in host.snapshot())
        if subs:
            rows.extend({k: r.get(k) for k in ('job_id', 'subagent_id', 'label', 'status', 'started_at')} for r in subs.snapshot())
        return json.dumps(rows, ensure_ascii=False), '成功', 'background jobs'
    if isinstance(job_id, str):
        if subs and job_id.startswith('sub-'):
            return subs.control({**args, 'action': action}, owner=owner)
        if host and job_id.startswith('host-'):
            return host.control(args, owner=owner)
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
