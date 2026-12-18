import os
import secrets
from collections.abc import Sequence

import httpx
import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool

from orchestramcp.adaptations import DELETE_NEEDS_OAUTH, OAUTH_ONLY_TAG
from orchestramcp.errors import (
    STATUS_HINTS,
    SUPPORT_ID_HEADER,
    OrchestraAPIError,
    is_waf_block,
    parse_error_response,
)
from orchestramcp.handwritten import OUTPOSTS_TAG
from orchestramcp.oauth import looks_like_jwt


class _BearerAuth(httpx.Auth):
    """Attach the current ORCHESTRA_API_KEY on each request.

    Reading the token per request (rather than baking it in) lets one cached
    client serve requests whose credentials change, as the Lambda handler does.
    """

    def auth_flow(self, request):
        token = os.getenv("ORCHESTRA_API_KEY")
        if not token:
            raise ValueError(
                "No Orchestra API key: send 'Authorization: Bearer <key>' to the hosted MCP "
                "endpoint, or set ORCHESTRA_API_KEY when running the server locally. Keys are "
                "issued in Orchestra workspace settings."
            )
        # The API accepts an API key for deletes; the MCP keeps them to people signed in.
        if request.method == "DELETE" and not looks_like_jwt(token):
            raise ToolError(DELETE_NEEDS_OAUTH)
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


class HideOAuthOnlyTools(Middleware):
    """Leave the OAuth-only tools out of the list given to a caller holding an API key.

    Calls to them with an API key are refused, so offering them only asks the caller,
    and whoever approves its tool calls, to try something that cannot work.
    """

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if looks_like_jwt(os.getenv("ORCHESTRA_API_KEY", "")):
            return tools
        return [tool for tool in tools if OAUTH_ONLY_TAG not in tool.tags]


OUTPOSTS_CHECK_TIMEOUT = 5.0


class HideOutpostToolsWithoutOutposts(Middleware):
    """Leave the outpost tools out of the list given to a caller with no outposts to use.

    One call to relay_srv's outpost list decides it: a 404 (the workspace doesn't use outposts)
    or an empty list hides them. Any other failure shows them, since relay_srv still refuses
    the calls the caller may not make. The server is stateless, so a caller given their first
    outpost sees the tools when they next reconnect.
    """

    def __init__(self, client: httpx.AsyncClient, relay_base_url: str):
        self._client = client
        self._outposts_url = f"{relay_base_url}/outposts"

    async def _has_outposts(self) -> bool:
        try:
            # Short, so a slow relay holds up the whole tool list only briefly
            response = await self._client.get(self._outposts_url, timeout=OUTPOSTS_CHECK_TIMEOUT)
        except OrchestraAPIError as exc:
            return exc.status_code != 404
        except Exception:
            return True
        try:
            outposts = response.json().get("outposts")
        except Exception:
            return True
        # An answer without the list is no answer
        return outposts is None or bool(outposts)

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if await self._has_outposts():
            return tools
        return [tool for tool in tools if OUTPOSTS_TAG not in tool.tags]


async def _add_support_id(request: httpx.Request) -> None:
    request.headers[SUPPORT_ID_HEADER] = secrets.token_hex(6)


async def _raise_on_error(response: httpx.Response) -> None:
    if response.is_success:
        return
    await response.aread()
    # The hints explain our APIs' refusals; a WAF block is not one of them.
    hint = None if is_waf_block(response) else STATUS_HINTS.get(response.status_code)
    raise OrchestraAPIError(response.status_code, parse_error_response(response), hint)


def build_http_client(base_url: str) -> httpx.AsyncClient:
    """Build the httpx client the generated tools call through.

    Keep-alive pooling is disabled: the Lambda handler runs each request in a fresh
    event loop, and a connection pooled on a prior (now-closed) loop cannot be reused.
    """
    return httpx.AsyncClient(
        base_url=base_url,
        auth=_BearerAuth(),
        timeout=30.0,
        limits=httpx.Limits(max_keepalive_connections=0),
        event_hooks={"request": [_add_support_id], "response": [_raise_on_error]},
    )
