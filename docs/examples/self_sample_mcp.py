"""Read-only local MCP example: count groups with no external side effects."""
from mcp.server.fastmcp import FastMCP

app = FastMCP('self_sample')


@app.tool()
def count_groups(total: int, group_size: int) -> int:
    if total < 0 or group_size < 1:
        raise ValueError('Use a nonnegative total and a positive group size.')
    return (total + group_size - 1) // group_size


if __name__ == '__main__':
    app.run(transport='stdio')
