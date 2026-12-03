"""Small stdio MCP server for subscription hub image generation."""

import asyncio
import json
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from app.hub_image import drain_background_cleanups, generate_image

mcp = FastMCP("Orchestra hub images")


@mcp.tool()
async def hub_generate_image(
    prompt: Annotated[str, Field(min_length=1, max_length=16000)],
    count: Annotated[int, Field(ge=1, le=4)] = 1,
    size: str = "",
    timeout_seconds: Annotated[int, Field(ge=1, le=1800)] = 300,
) -> CallToolResult:
    """Draw images using hub Codex's built-in generator; return local PNG paths.

    Size is a prompt hint (auto, WIDTHxHEIGHT or aspect such as 16:9), not an
    enforced pixel size. Uses the hub subscription, with no paid API fallback.
    Generation and download are bounded by timeout_seconds. Hub cleanup continues
    in the background after the local PNGs are verified.
    """
    result = await generate_image(prompt, count=count, size=size, timeout_seconds=timeout_seconds,
                                  background_cleanup=True)
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(result))],
                          isError=not result["ok"], structuredContent=result)


async def _run_stdio() -> None:
    try:
        await mcp.run_stdio_async()
    finally:
        await drain_background_cleanups()


if __name__ == "__main__":
    asyncio.run(_run_stdio())
