"""Account-free stdio server for MCP integration checks."""
import asyncio
import os
from pathlib import Path
import sys
import threading
from mcp.server.fastmcp import FastMCP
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
    if sys.argv[1:2] in (['--write-and-exit'], ['--write-and-error']):
        with Path(sys.argv[2]).open('a', encoding='utf-8') as output:
            output.write('once\n')
        if sys.argv[1] == '--write-and-error':
            raise RuntimeError('Follow-up step failed.')
        os._exit(1)
    await asyncio.sleep(25)
    return 'done'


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
