"""File-tool wiring for isolated Chat fixtures without starting desktop or web services."""
from veil.tools.tools_agent import mount_tools
from veil.tools.user_notices import UserNotices


def file_tool_options(files, memory_tools=None, *, store=None):
    store = store or files.store
    notices = UserNotices(store.root, files.cfg.id, cfg=files.cfg)
    notices.bind_background_jobs(getattr(files, 'host_execution_enabled', None))
    tools = mount_tools(files, memory_tools, jobs=lambda: getattr(notices, 'host_jobs', None))
    return {'tools': tools, 'files': files, 'memory_tools': memory_tools, 'notices': notices}
