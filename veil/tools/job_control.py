"""Status and control of background host jobs and sub-agents for long tasks."""
import json


def task_jobs(jobs, task_id):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    data = (*(host.snapshot() if host else ()), *(subs.snapshot() if subs else ()))
    return [{k: r[k] for k in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs') if k in r}
            for r in data if r.get('execution_task_id') == task_id]


def is_live_job_poll(name, args, result):
    if (name != 'long_task_status' or not isinstance(args, dict) or not args.get('job_id')
            or args.get('action', 'status') not in ('status', 'output') or not isinstance(result, str)):
        return False
    try:
        row = json.loads(result)
    except ValueError:
        return False
    return isinstance(row, dict) and args['job_id'] in (row.get('job_id'), row.get('subagent_id')) and row.get('status') in ('running', 'stopping')


def job_control(jobs, args, *, owner=False):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    job_id = str(args.get('job_id', ''))
    if subs and job_id.startswith('sub-'):
        return subs.control({**args, 'action': args.get('action', 'status')}, owner=owner)
    if args.get('action') == 'list' and set(args) == {'action'} and owner:
        if host and subs:
            rows = [*({k: r.get(k) for k in ('job_id', 'status', 'cwd', 'started_at')} for r in host.snapshot()),
                    *({k: r.get(k) for k in ('job_id', 'subagent_id', 'label', 'status', 'started_at')} for r in subs.snapshot())]
            return json.dumps(rows, ensure_ascii=False), '成功', 'background jobs'
        if host or subs:
            return (host or subs).control(args, owner=owner)
    if host and job_id.startswith('host-'):
        return host.control(args, owner=owner)
    job_id, action = args.get('job_id'), args.get('action', 'status')
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
