import os
import re

import httpx
import pytest
from fastmcp import Client, FastMCP

from orchestramcp.client import HideOutpostToolsWithoutOutposts, build_http_client
from orchestramcp.errors import OrchestraAPIError
from orchestramcp.handwritten import OUTPOSTS_TAG


def _client(handler, api_key="test-key"):
    if api_key is None:
        os.environ.pop("ORCHESTRA_API_KEY", None)
    else:
        os.environ["ORCHESTRA_API_KEY"] = api_key
    client = build_http_client("https://example.com/api/engine")
    client._transport = httpx.MockTransport(handler)
    return client


async def test_request_carries_current_bearer_token():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, api_key="key-a")
    await client.get("/public/pipelines")
    assert seen["auth"] == "Bearer key-a"

    # A later request picks up a rotated token without rebuilding the client.
    os.environ["ORCHESTRA_API_KEY"] = "key-b"
    await client.get("/public/pipelines")
    assert seen["auth"] == "Bearer key-b"


async def test_missing_token_raises():
    client = _client(lambda r: httpx.Response(200, json={}), api_key=None)
    with pytest.raises(ValueError, match="ORCHESTRA_API_KEY"):
        await client.get("/public/pipelines")


async def test_error_response_becomes_orchestra_error():
    client = _client(lambda r: httpx.Response(422, json={"detail": "bad input"}))
    with pytest.raises(OrchestraAPIError) as exc_info:
        await client.post("/public/pipelines", json={})
    assert exc_info.value.status_code == 422
    assert exc_info.value.message == "bad input"


async def test_requests_carry_a_fresh_support_id():
    seen = []

    def handler(request):
        seen.append(request.headers.get("X-Orchestra-Support-Id"))
        return httpx.Response(200, json={})

    client = _client(handler)
    await client.get("/public/pipelines")
    await client.get("/public/pipelines")
    assert all(re.fullmatch(r"[0-9a-f]{12}", support_id) for support_id in seen)
    assert seen[0] != seen[1]


async def test_waf_block_names_the_support_id():
    seen = {}

    def handler(request):
        seen["support_id"] = request.headers["X-Orchestra-Support-Id"]
        return httpx.Response(
            403,
            headers={"content-type": "text/html"},
            text="<html><head><title>403 Forbidden</title></head></html>",
        )

    client = _client(handler)
    with pytest.raises(OrchestraAPIError) as exc_info:
        await client.get("/public/pipelines")
    message = f"Your request was blocked. Contact Orchestra support with ID: {seen['support_id']}"
    assert exc_info.value.status_code == 403
    assert exc_info.value.message == message
    assert str(exc_info.value) == f"403: {message}"


async def test_json_403_keeps_the_api_message_and_hint():
    client = _client(lambda r: httpx.Response(403, json={"detail": "Forbidden"}))
    with pytest.raises(OrchestraAPIError) as exc_info:
        await client.get("/public/pipelines")
    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Forbidden"
    assert "Metadata API" in str(exc_info.value)


# --- hiding the outpost tools ---

# The real check, kept before conftest's autouse fixture replaces it for every other test
_REAL_HAS_OUTPOSTS = HideOutpostToolsWithoutOutposts._has_outposts
RELAY = "https://app.getorchestra.io/api/relay/requester/v1"


def _outpost_server(handler, monkeypatch) -> FastMCP:
    monkeypatch.setattr(HideOutpostToolsWithoutOutposts, "_has_outposts", _REAL_HAS_OUTPOSTS)
    server = FastMCP("test")

    @server.tool(tags={OUTPOSTS_TAG})
    def list_outposts() -> str:
        return ""

    @server.tool
    def whats_broken() -> str:
        return ""

    server.add_middleware(HideOutpostToolsWithoutOutposts(_client(handler), RELAY))
    return server


async def _listed(server: FastMCP) -> set[str]:
    async with Client(server) as client:
        return {tool.name for tool in await client.list_tools()}


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200, json={"worker_url": "w", "outposts": []}), id="none"),
        pytest.param(httpx.Response(404, json={"detail": "Not Found"}), id="not on allowlist"),
    ],
)
async def test_outpost_tools_hidden_from_a_caller_without_outposts(monkeypatch, response):
    requests = []

    def handler(request):
        requests.append(request)
        return response

    assert await _listed(_outpost_server(handler, monkeypatch)) == {"whats_broken"}
    assert [str(request.url) for request in requests] == [f"{RELAY}/outposts"]
    assert requests[0].headers["Authorization"] == "Bearer test-key"


def _unreachable(request):
    raise httpx.ConnectError("unreachable")


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(
            lambda request: httpx.Response(200, json={"outposts": [{"alias": "prod"}]}),
            id="some outposts",
        ),
        pytest.param(_unreachable, id="unreachable"),
        pytest.param(lambda request: httpx.Response(200, json={}), id="no list"),
        pytest.param(lambda request: httpx.Response(500, json={"detail": "boom"}), id="error"),
    ],
)
async def test_outpost_tools_shown_to_a_caller_with_outposts_or_when_unsure(monkeypatch, handler):
    assert await _listed(_outpost_server(handler, monkeypatch)) == {"list_outposts", "whats_broken"}
