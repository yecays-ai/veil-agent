"""Bounded host process output capture and formatting."""

import os


DEFAULT_MAX_RESULT_BYTES = 8192


def pipe_reader_until(stream, closing):
    """Read available bytes only; detached apps may retain their write handles."""
    fd = stream.fileno()
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
        peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD)
        peek.restype = wintypes.BOOL

        def available():
            size = wintypes.DWORD()
            if not peek(handle, None, 0, None, ctypes.byref(size), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return size.value
    else:
        from select import POLLIN, poll

        readable = poll()
        readable.register(fd, POLLIN)

        def available():
            return 65536 if readable.poll(0) else 0

    final_read = False

    def read():
        nonlocal final_read
        while not final_read:
            final_read = closing.is_set()
            size = available()
            if size:
                return os.read(fd, min(size, 65536))
            if not final_read:
                closing.wait(0.02)
        return b''

    return read


def _drain_stream(stream, cap_bytes, on_chunk=None, *, read_chunk=None):
    """Read stream to EOF keeping head+tail within cap_bytes; return (bytes_kept, total_bytes)."""
    head_limit = max(1024, cap_bytes // 2)
    tail_limit = max(1024, cap_bytes - head_limit)
    head = bytearray()
    tail = bytearray()
    total = 0
    truncated = False
    try:
        while True:
            chunk = read_chunk() if read_chunk else (stream.read1(8192) if on_chunk else stream.read(8192))
            if not chunk:
                break
            if on_chunk:
                on_chunk(chunk)
            total += len(chunk)
            if not truncated:
                if len(head) + len(chunk) <= cap_bytes:
                    head.extend(chunk)
                else:
                    combined = bytes(head) + chunk
                    head = bytearray(combined[:head_limit])
                    tail = bytearray(combined[-tail_limit:])
                    truncated = True
            else:
                tail.extend(chunk)
                if len(tail) > tail_limit:
                    del tail[:len(tail) - tail_limit]
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
    if not truncated:
        return bytes(head), total
    marker = f'\n...[output truncated in capture, total {total} bytes]...\n'.encode('utf-8')
    return bytes(head) + marker + bytes(tail), total


def _decode_host_bytes(raw):
    if not raw:
        return ''
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        for encoding in ('gbk', 'cp1252'):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw.decode('utf-8', errors='replace')


def truncate_utf8_middle(text, max_bytes, total_bytes=None):
    """Trim UTF-8 text to fit `max_bytes` while preserving both start and end (errors/summaries)."""
    raw = text.encode('utf-8')
    total = max(len(raw), total_bytes or 0)
    if len(raw) <= max_bytes:
        return text
    marker = f'\n...[truncated, total {total} bytes]...\n'
    marker_bytes = len(marker.encode('utf-8'))
    if max_bytes <= marker_bytes + 32:
        return raw[:max(0, max_bytes)].decode('utf-8', errors='ignore')
    budget = max_bytes - marker_bytes
    head_bytes = int(budget * 0.4)
    tail_bytes = budget - head_bytes
    head = raw[:head_bytes].decode('utf-8', errors='ignore')
    tail = raw[-tail_bytes:].decode('utf-8', errors='ignore') if tail_bytes > 0 else ''
    return head + marker + tail


def format_command_result(result, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES):
    """Render HostCommandResult into `(text, state)` within the tool result byte budget."""
    if result.error:
        return f'cwd: {result.cwd}\nerror: {result.error}', '出错'

    if result.stopped and not result.started:
        return f'cwd: {result.cwd}\nstatus: stopped before launch (command not started)', '被拒绝'
    header_lines = [f'cwd: {result.cwd}']
    if not result.cleanup_confirmed:
        trigger = 'timed_out' if result.timed_out else 'stop requested' if result.stopped else 'shell exited'
        header_lines.append(f'status: unknown ({trigger}; process tree exit not verified)')
        state = '失败'
    elif result.stopped:
        header_lines.append(f'status: stopped after {result.duration_seconds:.2f}s (process tree terminated)')
        state = '出错'
    elif result.timed_out:
        header_lines.append(f'status: timed_out after {result.duration_seconds:.2f}s (process tree terminated)')
        state = '出错'
    else:
        header_lines.append(f'exit_code: {result.exit_code}')
        state = '成功' if result.exit_code == 0 else '出错'

    header = '\n'.join(header_lines)
    header_bytes = len(header.encode('utf-8'))
    remaining = max(256, max_result_bytes - header_bytes - 48)
    stdout = result.stdout.rstrip('\r\n')
    stderr = result.stderr.rstrip('\r\n')

    sections = [header]
    if stdout and stderr:
        err_budget = min(len(stderr.encode('utf-8')), max(remaining // 2, 256))
        out_budget = max(128, remaining - err_budget)
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, out_budget, result.stdout_bytes))
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, err_budget, result.stderr_bytes))
    elif stdout:
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, remaining, result.stdout_bytes))
    elif stderr:
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, remaining, result.stderr_bytes))
    else:
        sections.append('(no output)')
    return '\n'.join(sections), state
