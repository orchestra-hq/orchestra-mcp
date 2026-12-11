import json

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult

from orchestramcp.handwritten import MAX_RESULT_CHARS


def shrink_page(page: dict) -> dict:
    """Reduce an oversized page to the largest page size that divides it and fits, so
    its records are exactly one page at that size. No record is cut."""
    size = page["pageSize"]
    for new_size in (d for d in range(size - 1, 0, -1) if size % d == 0):
        first = ((page.get("page") or 1) - 1) * size // new_size + 1
        smaller = {
            **page,
            "page": first,
            "pageSize": new_size,
            "results": page["results"][:new_size],
            "note": f"Page too large; continue with page={first + 1}, page_size={new_size}.",
        }
        if new_size == 1 or len(json.dumps(smaller, ensure_ascii=False)) <= MAX_RESULT_CHARS:
            return smaller
    return page


class PageSizeMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        result = await call_next(context)
        payload = result.structured_content or {}
        # FastMCP wraps some generated tools' output as {"result": ...}.
        wrapped = set(payload) == {"result"}
        page = payload["result"] if wrapped else payload
        if not (
            isinstance(page, dict)
            and isinstance(page.get("pageSize"), int)
            and isinstance(page.get("results"), list)
            and len(json.dumps(page, ensure_ascii=False)) > MAX_RESULT_CHARS
        ):
            return result
        smaller = shrink_page(page)
        # Meta skips outputSchema validation, which the added note would fail.
        return ToolResult(
            structured_content={"result": smaller} if wrapped else smaller,
            meta=result.meta or {},
        )
