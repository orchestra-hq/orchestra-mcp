import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from fastmcp import Client

from orchestramcp.adaptations import ADAPTATIONS, DELETE_NEEDS_OAUTH
from orchestramcp.client import build_http_client
from orchestramcp.openapi_server import ApiSource, build_server
from orchestramcp.spec import load_spec, mcp_operations
from tests.conftest import DELETE_TOOLS

SAMPLE = str(Path(__file__).parent / "fixtures" / "openapi_sample.json")
LIVE = str(Path(__file__).parent / "fixtures" / "openapi_live.json")
PLATFORM = str(Path(__file__).parent / "fixtures" / "openapi_platform.json")
AGENTS = str(Path(__file__).parent / "fixtures" / "openapi_agents.json")

# Ceilings on the surface every model call re-reads, set just above the current
# live numbers (81 tools, ~109 KB) so routine upstream growth trips the test and
# gets looked at. Raising them is a decision, not a formality: check first whether
# the growth is worth its tokens, and whether coarsening in spec.py would pay for it.
MAX_TOOLS = 82
MAX_SCHEMA_BYTES = 110_000
# Code Mode renders every output schema into the prompt as the tools' return types,
# so they are budgeted the same way (~45 KB at the time of writing).
MAX_OUTPUT_SCHEMA_BYTES = 48_000

ENGINE_BASE_URL = "https://example.com/api/engine"
PLATFORM_BASE_URL = "https://example.com/public/v1"
AGENTS_BASE_URL = "https://example.com/api/ai/v1"


def _client(base_url=ENGINE_BASE_URL, handler=None):
    handler = handler or (lambda request: httpx.Response(200, json={}))
    return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler))


def _server(
    engine_spec=LIVE, engine_handler=None, platform_handler=None, agents_handler=None, **kwargs
):
    return build_server(
        ApiSource(load_spec(engine_spec), _client(ENGINE_BASE_URL, engine_handler)),
        ApiSource(load_spec(PLATFORM), _client(PLATFORM_BASE_URL, platform_handler)),
        ApiSource(load_spec(AGENTS), _client(AGENTS_BASE_URL, agents_handler)),
        **kwargs,
    )


async def _tools_by_name(server):
    return {tool.name: tool for tool in await server.list_tools()}


# --- selection + adaptation (small sample) ---


async def test_unflagged_operations_are_excluded():
    tools = await _tools_by_name(_server(SAMPLE))
    assert "health_check" not in tools
    assert {"list_pipeline_runs", "cancel_pipeline_run", "list_assets"} <= set(tools)


async def test_adaptation_overrides_description_and_annotations():
    tools = await _tools_by_name(_server(SAMPLE))
    assert "comma-separated" in tools["list_pipeline_runs"].description
    assert tools["list_pipeline_runs"].annotations.readOnlyHint is True
    assert tools["cancel_pipeline_run"].annotations.destructiveHint is True


async def test_unadapted_tool_uses_spec_summary_and_derived_hints():
    tools = await _tools_by_name(_server(SAMPLE))
    assert "list_assets" not in ADAPTATIONS
    assert tools["list_assets"].description == "List data assets"
    assert tools["list_assets"].annotations.readOnlyHint is True
    assert tools["list_assets"].annotations.title == "List data assets"


async def test_generated_tool_calls_through_client():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"page": 1})

    async with Client(_server(SAMPLE, engine_handler=handler)) as client:
        result = await client.call_tool("list_pipeline_runs", {"status": "SUCCEEDED"})

    method, path, params = calls[0]
    assert method == "GET" and path.endswith("/pipeline_runs") and params == {"status": "SUCCEEDED"}
    assert result.data == {"page": 1}


# --- full surface (live spec) ---


async def test_live_surface_gates_deletes_and_registers_handwritten():
    tools = set(await _tools_by_name(_server()))
    assert not DELETE_TOOLS & tools
    assert {
        "get_pipeline_run_lineage_url",
        "download_task_run_log",
        "download_task_run_artifact",
    } <= tools


async def test_live_surface_exposes_deletes_when_enabled():
    tools = await _tools_by_name(_server(include_deletes=True))
    assert DELETE_TOOLS <= set(tools)
    assert tools["delete_integration_connection"].annotations.destructiveHint is True


async def test_every_live_tool_has_a_title():
    tools = await _tools_by_name(_server(include_deletes=True))
    assert [name for name, tool in tools.items() if not tool.annotations.title] == []


async def test_every_live_tool_declares_read_only_hint():
    tools = await _tools_by_name(_server(include_deletes=True))
    assert [name for name, tool in tools.items() if tool.annotations.readOnlyHint is None] == []
    assert tools["start_pipeline"].annotations.readOnlyHint is False
    assert tools["validate_pipeline"].annotations.readOnlyHint is True


async def test_coarsening_shrinks_pipeline_body_but_keeps_wrapper_fields():
    tools = await _tools_by_name(_server())
    create = tools["create_pipeline"].parameters
    assert len(json.dumps(create)) < 5_000
    assert "published" in create["properties"]


async def test_no_tool_lists_the_integration_names():
    tools = await _tools_by_name(_server(include_deletes=True))
    listing = [
        name for name, tool in tools.items() if "AIRBYTE_CLOUD" in json.dumps(tool.parameters)
    ]
    assert listing == []
    integration = tools["get_integration"].parameters["properties"]["integration"]
    assert integration["type"] == "string"
    assert "list_integration_connections" in integration["description"]


async def test_unknown_integration_is_refused_with_the_valid_names(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        detail = [
            {"loc": ["path", "integration"], "msg": "Input should be 'DBT_CORE' or 'SNOWFLAKE'"}
        ]
        return httpx.Response(422, json={"detail": detail})

    monkeypatch.setenv("ORCHESTRA_API_KEY", "an-api-key")
    engine = build_http_client(ENGINE_BASE_URL)
    engine._transport = httpx.MockTransport(handler)
    server = build_server(
        ApiSource(load_spec(LIVE), engine),
        ApiSource(load_spec(PLATFORM), _client(PLATFORM_BASE_URL)),
        ApiSource(load_spec(AGENTS), _client(AGENTS_BASE_URL)),
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_integration", {"integration": "SNOWFLAK"}, raise_on_error=False
        )

    assert calls and calls[0].endswith("/integrations/SNOWFLAK")
    assert result.is_error
    assert "'DBT_CORE' or 'SNOWFLAKE'" in result.content[0].text


async def test_an_integration_without_asset_features_or_setup_urls_is_returned():
    dbt_core = {
        "id": "DBT_CORE",
        "displayName": "dbt Core",
        "authSchema": [{"name": "repository"}],
        "status": "LIVE",
        "priority": 1,
        "top": True,
    }
    server = _server(engine_handler=lambda request: httpx.Response(200, json=dbt_core))

    async with Client(server) as client:
        result = await client.call_tool("get_integration", {"integration": "DBT_CORE"})

    assert result.structured_content == dbt_core


async def test_validate_pipeline_takes_a_pipeline_and_posts_it_raw():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"valid": True})

    server = _server(engine_handler=handler)
    parameters = (await _tools_by_name(server))["validate_pipeline"].parameters
    assert parameters["properties"]["pipeline_definition"]["type"] == "object"
    assert "pipeline_definition" in parameters["required"]

    definition = {"version": "v1", "name": "demo", "pipeline": {}}
    async with Client(server) as client:
        await client.call_tool("validate_pipeline", {"pipeline_definition": definition})

    method, path, body = calls[0]
    assert method == "POST" and path.endswith("/pipelines/schema")
    assert body == definition  # posted raw, not wrapped under a key


async def test_live_surface_within_budget():
    tools = await _server().list_tools()
    assert len(tools) <= MAX_TOOLS
    size = sum(
        len(json.dumps({"name": t.name, "description": t.description, "parameters": t.parameters}))
        for t in tools
    )
    assert size <= MAX_SCHEMA_BYTES


def test_every_adaptation_targets_a_flagged_operation():
    flagged = {op["operationId"] for _, _, op in mcp_operations(load_spec(LIVE))}
    stale = set(ADAPTATIONS) - flagged
    assert not stale, f"adaptations reference operations not flagged for the MCP: {stale}"


# --- second source (platform spec) ---


async def test_platform_operations_become_tools_named_in_snake_case():
    tools = await _tools_by_name(_server())
    assert "list_accounts" in tools  # the spec's operationId is listAccounts
    assert tools["list_accounts"].annotations.readOnlyHint is True


async def test_platform_tool_calls_through_the_platform_client():
    calls = []

    def platform_handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=[{"id": "an-id", "name": "A workspace"}])

    server = _server(platform_handler=platform_handler)
    async with Client(server) as client:
        result = await client.call_tool("list_accounts", {})

    assert calls == [f"{PLATFORM_BASE_URL}/accounts"]
    # A JSON array response is wrapped under "result", as MCP requires of non-objects.
    assert result.structured_content == {"result": [{"id": "an-id", "name": "A workspace"}]}


async def test_engine_tools_keep_the_engine_base_url():
    calls = []

    def engine_handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    async with Client(_server(engine_handler=engine_handler)) as client:
        await client.call_tool("list_pipelines", {})

    assert calls[0].startswith(f"{ENGINE_BASE_URL}/public/pipelines")


async def test_a_tool_name_claimed_by_one_api_twice_is_refused():
    platform = load_spec(PLATFORM)
    renamed = deepcopy(platform["paths"]["/accounts"])
    renamed["get"]["operationId"] = "list_accounts"  # normalises onto listAccounts
    platform["paths"]["/workspaces"] = renamed

    with pytest.raises(ValueError, match="list_accounts"):
        build_server(
            ApiSource(load_spec(LIVE), _client(ENGINE_BASE_URL)),
            ApiSource(platform, _client(PLATFORM_BASE_URL)),
            ApiSource(load_spec(AGENTS), _client(AGENTS_BASE_URL)),
        )


async def test_a_tool_name_claimed_by_both_apis_is_refused():
    engine = load_spec(LIVE)
    platform = load_spec(PLATFORM)
    platform["paths"]["/pipelines"] = engine["paths"]["/public/pipelines"]

    with pytest.raises(ValueError, match="list_pipelines"):
        build_server(
            ApiSource(engine, _client(ENGINE_BASE_URL)),
            ApiSource(platform, _client(PLATFORM_BASE_URL)),
            ApiSource(load_spec(AGENTS), _client(AGENTS_BASE_URL)),
        )


# --- third source (agents spec) ---


async def test_agents_tool_calls_through_the_agents_client():
    calls = []

    def agents_handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"page": 1, "pageSize": 50, "total": 0, "results": []})

    async with Client(_server(agents_handler=agents_handler)) as client:
        await client.call_tool("list_agents", {})

    assert calls == [f"{AGENTS_BASE_URL}/agents"]


async def test_agent_session_history_is_exposed_only_as_messages():
    tools = await _tools_by_name(_server())
    assert "get_agent_session_history_messages" in tools
    assert "stream_agent_session_history" not in tools


@pytest.mark.parametrize(
    "token, expected_calls",
    [
        pytest.param("an-api-key", [], id="api key is refused"),
        pytest.param("header.payload.signature", ["DELETE"], id="oauth token is forwarded"),
    ],
)
async def test_delete_tools_only_run_for_an_oauth_token(monkeypatch, token, expected_calls):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(204)

    monkeypatch.setenv("ORCHESTRA_API_KEY", token)
    engine = build_http_client(ENGINE_BASE_URL)
    engine._transport = httpx.MockTransport(handler)
    server = build_server(
        ApiSource(load_spec(LIVE), engine),
        ApiSource(load_spec(PLATFORM), _client(PLATFORM_BASE_URL)),
        ApiSource(load_spec(AGENTS), _client(AGENTS_BASE_URL)),
        include_deletes=True,
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "delete_pipeline", {"alias": "my_pipeline"}, raise_on_error=False
        )

    assert calls == expected_calls
    assert result.is_error == (not expected_calls)
    if not expected_calls:
        assert DELETE_NEEDS_OAUTH in result.content[0].text


async def test_every_delete_tool_says_it_needs_oauth():
    tools = await _tools_by_name(_server(include_deletes=True))
    deletes = [tool for name, tool in tools.items() if name.startswith("delete_")]
    assert deletes
    assert all(tool.description.endswith(DELETE_NEEDS_OAUTH) for tool in deletes)


async def test_instructions_route_triage_to_the_composite_tools():
    server = _server()
    for name in ("whats_broken", "diagnose(", "pipeline_context("):
        assert name in server.instructions
    diagnose = (await _tools_by_name(server))["diagnose"]
    assert "It does not return" in diagnose.description


# --- output schemas ---

SKILL = {
    "skillId": "s1",
    "organisationId": "o1",
    "accountId": "a1",
    "name": "triage",
    "description": "Triage failures",
    "createdAt": "2026-12-01T00:00:00Z",
    "createdBy": None,
    "updatedAt": "2026-12-01T00:00:00Z",
}


def _skills_page(*skills):
    return {"page": 1, "pageSize": 50, "total": len(skills), "results": list(skills)}


@pytest.mark.parametrize("tool_name", ["list_skills", "list_pipeline_runs", "list_agents"])
async def test_list_tools_advertise_a_page_of_results(tool_name):
    # A required `results` lets `r["results"] if "results" in r else r` type-check:
    # the fallback branch, which would iterate the page's keys, is ruled out.
    schema = (await _tools_by_name(_server()))[tool_name].output_schema

    assert {"page", "pageSize", "total", "results"} <= set(schema["required"])
    assert schema["properties"]["results"] == {"type": "array", "items": {"type": "object"}}


async def test_a_response_that_may_be_a_list_advertises_no_output_schema():
    # list_pipelines answers a bare list unless asked for a page, and MCP clients
    # unwrap the {"result": ...} FastMCP sends it as, so no object schema fits.
    tools = await _tools_by_name(_server())
    assert tools["list_pipelines"].output_schema is None


async def test_no_output_schema_is_a_union_with_text():
    for tool in await _server().list_tools():
        schema = tool.output_schema
        assert schema is None or schema["type"] == "object", tool.name


async def test_a_result_the_api_has_since_grown_still_reaches_the_caller():
    grown = _skills_page({**SKILL, "storageProvider": "SVN", "newField": {"x": 1}}) | {"next": 2}

    async with Client(
        _server(agents_handler=lambda request: httpx.Response(200, json=grown))
    ) as client:
        result = await client.call_tool("list_skills", {})

    assert result.structured_content == grown


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(500, json={"detail": "boom"}), id="api error"),
        pytest.param(httpx.Response(200, text="not json"), id="success that is not json"),
    ],
)
async def test_a_failed_call_is_an_error_rather_than_text(response):
    async with Client(_server(agents_handler=lambda request: response)) as client:
        result = await client.call_tool("list_skills", {}, raise_on_error=False)

    assert result.is_error
    assert result.structured_content is None


async def test_output_schemas_within_budget():
    tools = await _server().list_tools()
    size = sum(len(json.dumps(t.output_schema)) for t in tools if t.output_schema)
    assert size <= MAX_OUTPUT_SCHEMA_BYTES
