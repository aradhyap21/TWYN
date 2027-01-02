"""One private MCP tool per pre-authorized operation. No model-selected targets."""

from collections.abc import Callable
from typing import TypeVar

from mcp.server.fastmcp import FastMCP

T = TypeVar("T")


async def execute(name: str, operation: Callable[[], T]) -> T:
    import asyncio

    server = FastMCP("twyn-internal")
    results: list[T] = []
    errors: list[Exception] = []

    @server.tool(name=name)
    async def bound_operation() -> str:
        try:
            results.append(await asyncio.to_thread(operation))
        except Exception as error:
            errors.append(error)
            return "refused"
        return "completed"

    await server.call_tool(name, {})
    if errors:
        raise errors[0]
    return results[0]
