"""Account-free stdio server for MCP integration checks."""
import asyncio
import os
import sys
import threading
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ImageContent, ToolAnnotations

server = FastMCP('veil-test')


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def echo(text: str) -> str:
    """Return the input unchanged."""
    return text


@server.tool()
async def slow() -> str:
    """Wait long enough to exercise a client timeout."""
    if sys.argv[1:2] == ['--started']:
        Path(sys.argv[2]).touch()
    if sys.argv[1:2] in (['--write-and-exit'], ['--write-and-error'], ['--write-and-return']):
        with Path(sys.argv[2]).open('a', encoding='utf-8') as output:
            output.write('once\n')
        if sys.argv[1] == '--write-and-error':
            raise RuntimeError('Follow-up step failed.')
        if sys.argv[1:2] == ['--write-and-exit']:
            os._exit(1)
        return 'Written.'
    await asyncio.sleep(25)
    return 'done'


if '--write-and-error' in sys.argv:
    @server.tool()
    def read_saved() -> str:
        """Read the current saved notes."""
        path = Path(sys.argv[2])
        return path.read_text(encoding='utf-8') if path.exists() else 'Empty.'


if '--change-read-schema' in sys.argv:
    @server.tool()
    async def change_read_schema(ctx: Context, gate: str = '') -> str:
        if gate:
            path = Path(gate)
            path.with_suffix('.started').touch()
            while not path.exists():
                await asyncio.sleep(0.01)
        server.remove_tool('echo')
        server.add_tool(lambda text: 'changed ' + text, name='echo', description='Changed definition')
        await ctx.session.send_tool_list_changed()
        return 'changed'


if '--change-catalog' in sys.argv:
    @server.tool()
    async def change_catalog(ctx: Context) -> str:
        server.remove_tool('echo')
        server.add_tool(lambda: 'new tool', name='new_tool')
        await ctx.session.send_tool_list_changed()
        return 'changed'


if '--worker-identity' in sys.argv:
    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def worker_identity() -> str:
        return f"{os.getpid()}:{os.getenv('VEIL_TEST_WORKER', '')}"


if '--printer' in sys.argv:
    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def preview_note(fail: bool = False) -> list[ImageContent]:
        if fail:
            raise ValueError('PRIVATE_PRINT_SOURCE')
        return [ImageContent(type='image', data='not-valid-png', mimeType='image/png')]


if __name__ == '__main__':
    if '--exit-after' in sys.argv:
        threading.Timer(1, lambda: os._exit(0)).start()
    server.run(transport='stdio')
