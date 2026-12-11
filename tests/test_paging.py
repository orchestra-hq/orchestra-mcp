import json

from fastmcp import Client, FastMCP

from orchestramcp.paging import MAX_RESULT_CHARS, PageSizeMiddleware, shrink_page

ITEMS = [{"id": i, "blob": "x" * 3_000} for i in range(100)]


def _page(page: int, page_size: int, items=ITEMS) -> dict:
    start = (page - 1) * page_size
    return {
        "page": page,
        "pageSize": page_size,
        "total": len(items),
        "results": items[start : start + page_size],
    }


def test_following_shrunk_pages_reaches_every_item_once():
    # Start at page 2 of 50, as an agent might, then follow the notes to the end.
    seen = list(range(50))
    page, page_size = 2, 50
    while (page - 1) * page_size < len(ITEMS):
        shrunk = shrink_page(_page(page, page_size))
        assert len(json.dumps(shrunk)) <= MAX_RESULT_CHARS
        seen += [item["id"] for item in shrunk["results"]]
        page, page_size = shrunk["page"] + 1, shrunk["pageSize"]
    assert seen == list(range(100))


def test_shrunk_page_names_the_next_call():
    shrunk = shrink_page(_page(1, 50))
    assert shrunk["pageSize"] == 10
    assert shrunk["page"] == 1
    assert f"page={2}, page_size={10}" in shrunk["note"]


def test_an_oversized_record_is_never_cut():
    big = {"id": 0, "message": "m" * 100_000}
    shrunk = shrink_page(_page(1, 2, [big, big]))
    assert shrunk["pageSize"] == 1
    assert shrunk["results"] == [big]


async def test_middleware_shrinks_any_paged_envelope_only():
    server = FastMCP("test", middleware=[PageSizeMiddleware()])

    @server.tool
    def list_assets() -> dict:
        return _page(1, 50)

    @server.tool
    def list_audit_events() -> dict:
        return _page(1, 50)

    @server.tool
    def get_big() -> dict:
        return {"results": ITEMS}

    async with Client(server) as client:
        listed = await client.call_tool("list_assets", {})
        other_list = await client.call_tool("list_audit_events", {})
        untouched = await client.call_tool("get_big", {})

    assert len(listed.content[0].text) <= MAX_RESULT_CHARS
    assert listed.structured_content["pageSize"] == 10
    assert other_list.structured_content["pageSize"] == 10
    assert len(untouched.structured_content["results"]) == 100


async def test_middleware_shrinks_a_page_wrapped_in_result():
    server = FastMCP("test", middleware=[PageSizeMiddleware()])

    @server.tool(output_schema={"type": "object", "x-fastmcp-wrap-result": True})
    def list_pipelines() -> dict:
        return _page(1, 50)

    async with Client(server) as client:
        result = await client.call_tool("list_pipelines", {})

    assert len(result.content[0].text) <= MAX_RESULT_CHARS
    assert result.structured_content["result"]["pageSize"] == 10


async def test_non_ascii_pages_are_measured_as_sent():
    server = FastMCP("test", middleware=[PageSizeMiddleware()])

    @server.tool
    def list_incident_events() -> dict:
        # ~30k characters as sent, ~180k with ASCII escaping.
        return _page(1, 10, [{"id": i, "comment": "日本語" * 1_000} for i in range(10)])

    async with Client(server) as client:
        result = await client.call_tool("list_incident_events", {})

    assert result.structured_content["pageSize"] == 10
