"""Tool response compatibility for Google's Connected Apps platform."""

from collections.abc import Mapping

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext


def is_google_client(headers: Mapping[str, str] | None) -> bool:
    """Identify the Connected Apps User-Agent for response formatting only."""
    return any(
        name.lower() == "user-agent" and value.strip().lower() == "google"
        for name, value in (headers or {}).items()
    )


async def google_compatibility(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    result = await call_next(ctx)
    if not isinstance(result, dict) or not is_google_client(getattr(ctx.request, "headers", None)):
        return result

    # call_next returns the SDK's serialized result. Google currently reads
    # the JSON TextContent that already accompanies structured content.
    if ctx.method == "tools/call":
        return {key: value for key, value in result.items() if key != "structuredContent"}

    if ctx.method == "tools/list":
        tools = [
            {key: value for key, value in tool.items() if key != "outputSchema"}
            for tool in result["tools"]
        ]
        return {**result, "tools": tools}

    return result
