"""Status and control of background host jobs and sub-agents for long tasks."""
import json
import re
from types import SimpleNamespace

from veil.core.facts import stable_hash, text_page

HOST_OUTPUT_PAGE_BYTES = 8192
DIRECTORY_KEYS = {'action', 'offset', 'limit', 'version'}
MAX_LABEL_CHARS = 60


def job_label(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(value.strip()) > MAX_LABEL_CHARS:
        raise ValueError(f'label must be a string up to {MAX_LABEL_CHARS} characters.')
    return value.strip()


def detail_page(args, key, raw, version, id_field, label, metadata=None):
    offset, limit = args.get('offset', 0), args.get('limit')
    if type(offset) is not int or not 0 <= offset <= len(raw):
        return 'Invalid detail offset.', '被拒绝', label
    if limit is not None and (type(limit) is not int or limit < 1):
        return 'limit must be a positive integer.', '被拒绝', label
    page = text_page(key, raw, offset, version, HOST_OUTPUT_PAGE_BYTES, id_field=id_field,
                     limit=limit, metadata=metadata)
    if page is None:
        return 'Detail page does not fit the result capacity.', '出错', label
    return page, '成功', label


def directory_page(args, kind, ids, lookup, fields, *, version=None):
    offset, limit = args.get('offset', 0), args.get('limit', 24)
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        return 'Use a non-negative offset and a positive entry limit.', '被拒绝', kind
    version = version or stable_hash(ids)
    if (offset or 'version' in args) and args.get('version') != version:
        return 'Directory changed or version missing. Restart at the first page.', '被拒绝', kind
    rows, next_offset = [], None
    for index in range(offset, len(ids)):
        if not (row := lookup(ids[index])):
            continue
        if len(rows) == min(limit, 24):
            next_offset = index
            break
        rows.append({k: row[k] for k in fields if k in row})
    return json.dumps({kind: rows, 'next_offset': next_offset, 'version': version}, ensure_ascii=False), '成功', kind


def job_status_tool(jobs=None, *, owner=False, subagent=False, task_control=False, wake_id=None):
    host = subagent or getattr(jobs, 'host_jobs', None) is not None
    subs = getattr(jobs, 'subagents', None)
    actions = ['status'] if subagent else ['status', 'detail']
    props = {'action': {'type': 'string', 'enum': actions}, 'offset': {'type': 'integer', 'minimum': 0}}
    schema = {'type': 'object', 'properties': props, 'additionalProperties': False}
    if subagent:
        schema['required'] = ['job_id']
        description = 'Check, stop or read your own background job.'
        actions.append('stop')
    else:
        description = 'Task or subagent receipts. Continue with next_offset as offset.'
        props['limit'] = {'type': 'integer', 'minimum': 1, 'description': 'Detail characters or up to 24 entries.'}
        if owner or wake_id:
            actions.append('history')
            props['task_id'] = {'type': 'string', 'description': 'Use history IDs for detail.'}
        if wake_id:
            props['wake'] = {'type': 'boolean', 'description': 'With detail, read current autonomous wake receipts.'}
        if subs:
            props['wait_seconds'] = {'type': 'integer', 'minimum': 0, 'maximum': 30, 'description': 'Subagent status only.'}
        if (owner and (host or subs)) or (task_control and subs):
            actions.extend(('stop', 'list'))
            if not owner:
                description += ' List and stop only subagents of this task.'
        if 'history' in actions or 'list' in actions:
            props['version'] = {'type': 'string', 'description': 'Required for directory continuation.'}
    if host or subs:
        props['job_id'] = {'type': 'string', 'description': 'For a specific job.'}
    if host:
        actions.append('output')
        description += ' Host output uses byte offsets. An unchanged next_offset means no more bytes available yet.'
        props.update(stream={'type': 'string', 'enum': ['stdout', 'stderr']},
                     max_bytes={'type': 'integer', 'minimum': 4, 'maximum': HOST_OUTPUT_PAGE_BYTES})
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
    if not isinstance(output, dict):
        return ''
    if 'jobs' in output or 'tasks' in output:
        return 'Reread the same directory with a smaller limit.'
    job = str(output.get('job_id', ''))
    if re.fullmatch(r'sub-[0-9a-f]{16}', job):
        return f"Reread with quest_check(action=detail, job_id={job}, offset={output.get('offset', 0)}) and a smaller limit."
    if 'text' in output and 'next_offset' in output:
        target = ', wake=true' if 'wake_id' in output else (f", task_id={output['task_id']}" if output.get('archived') else '')
        return f"Reread with quest_check(action=detail{target}, offset={output.get('offset', 0)}) and a smaller limit."
    if 'task_id' in output and 'progress' in output:
        return 'Read the current task with quest_check(action=detail) and a smaller limit.'
    if not re.fullmatch(r'host-[0-9a-f]{16}', job):
        return ''
    if (stream := output.get('stream')) in ('stdout', 'stderr') and type(offset := output.get('offset')) is int:
        if output.get('retained') is False and output.get('status') not in ('submitted', 'running', 'stopping'):
            return f'No {stream} log was retained for job_id={job}.'
        return f'Reread with quest_check(action=output, job_id={job}, stream={stream}, offset={offset}) and a smaller max_bytes (minimum 4).'
    return f'Check job_id={job} with quest_check for status and retained output.'


def job_control(jobs, args, *, owner=False, task_id=None, should_stop=None):
    host, subs = getattr(jobs, 'host_jobs', None), getattr(jobs, 'subagents', None)
    job_id, action = args.get('job_id', ''), args.get('action', 'status')
    if action == 'list' and args.keys() <= DIRECTORY_KEYS and (owner or (subs and task_id)) and (host or subs):
        scope = None if owner else task_id
        refs = {job: manager for manager in (host if owner else None, subs) if manager
                for job in manager.record_ids(scope)}
        ids = sorted(refs, key=lambda job: job not in refs[job].active)
        return directory_page(args, 'jobs', ids, lambda job: refs[job].record(job, scope),
                              ('job_id', 'subagent_id', 'label', 'status', 'started_at', 'cwd'))
    if isinstance(job_id, str):
        if subs and job_id.startswith('sub-'):
            return subs.control({**args, 'action': action}, owner=owner, task_control=bool(task_id), should_stop=should_stop)
        if host and job_id.startswith('host-'):
            return host.control(args, owner=owner)
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
