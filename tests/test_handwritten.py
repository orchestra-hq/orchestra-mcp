import asyncio
import base64
import json
import os
import re
from datetime import datetime, timedelta

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from orchestramcp.client import build_http_client
from orchestramcp.handwritten import (
    CHUNK_BYTES,
    LOG_TAIL_BYTES,
    MAX_ARTIFACT_NAMES,
    MAX_DOWNLOAD_BYTES,
    MAX_FAILED_TASKS_PER_RUN,
    MAX_SIBLING_TASK_RUNS,
    MAX_WINDOW_HOURS,
    RUN_TASK_RUNS_PAGE_SIZE,
    _duration_seconds,
    register_handwritten,
)


def _server(handler=None, ui_base_url="https://stage.getorchestra.io"):
    handler = handler or (lambda request: httpx.Response(200, content=b""))
    client = httpx.AsyncClient(
        base_url="https://example.com/api/engine", transport=httpx.MockTransport(handler)
    )
    server = FastMCP("test")
    register_handwritten(server, client, ui_base_url)
    return server


DOWNLOAD_TOOLS = ("download_task_run_log", "download_task_run_artifact")


def _download_result(result) -> dict:
    return result.structured_content


async def test_lineage_url_uses_ui_base():
    async with Client(_server(ui_base_url="https://stage.getorchestra.io")) as client:
        result = await client.call_tool("get_pipeline_run_lineage_url", {"pipeline_run_id": "r1"})
    assert result.data == "https://stage.getorchestra.io/pipeline-runs/r1/lineage"


def _file_server(data: bytes, honour_range: bool = True):
    """Serve ``data`` the way the download endpoints do, recording each Range asked for."""
    calls = []

    def handler(request):
        calls.append((str(request.url), request.headers.get("Range")))
        if not honour_range:
            return httpx.Response(200, content=data)
        if not data:
            return httpx.Response(416, headers={"Content-Range": "bytes */0"})
        first, last = request.headers["Range"].removeprefix("bytes=").split("-")
        start = max(0, len(data) - int(last)) if first == "" else int(first)
        end = len(data) - 1 if first == "" or not last else min(int(last), len(data) - 1)
        if start >= len(data):
            return httpx.Response(416, headers={"Content-Range": f"bytes */{len(data)}"})
        return httpx.Response(
            206,
            content=data[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
        )

    return handler, calls


ARGS = {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "f"}


async def _read_all(client, tool: str) -> bytes:
    """Read a file by advancing the range from content_range, as an agent would."""
    content, range_header = b"", None
    while True:
        result = await client.call_tool(tool, {**ARGS, "range_header": range_header})
        data = _download_result(result)
        # Claude Code's limit; heavy JSON escaping can take text past MAX_RESULT_CHARS.
        assert len(json.dumps(data, ensure_ascii=False)) <= 50_000
        decode = base64.b64decode if data["encoding"] == "base64" else str.encode
        content += decode(data["content"])
        end, total = map(int, re.match(r"bytes \d+-(\d+)/(\d+)", data["content_range"]).groups())
        if end + 1 >= total:
            return content
        range_header = f"bytes={end + 1}-{end + CHUNK_BYTES}"


async def test_download_log_returns_text_and_the_servers_content_range():
    handler, calls = _file_server(b"hello logs")

    async with Client(_server(handler)) as client:
        result = await client.call_tool("download_task_run_log", ARGS)

    assert _download_result(result) == {
        "filename": "f",
        "content": "hello logs",
        "encoding": "utf-8",
        "size_bytes": 10,
        "content_range": "bytes 0-9/10",
    }
    url, range_header = calls[0]
    assert url.endswith("/api/engine/public/pipeline_runs/pr/task_runs/tr/logs/download?filename=f")
    assert range_header == f"bytes=0-{CHUNK_BYTES - 1}"
    [block] = result.content
    assert "hello logs" not in block.text


async def test_download_tools_advertise_an_object_output_schema():
    async with Client(_server()) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    for name in DOWNLOAD_TOOLS:
        schema = tools[name].outputSchema
        assert schema["type"] == "object", name
        assert set(schema["properties"]) == {
            "filename",
            "content",
            "encoding",
            "size_bytes",
            "content_range",
        }


async def test_download_artifact_forwards_range_and_returns_binary_as_base64():
    data = bytes(range(255, -1, -1))  # starts with bytes that are never UTF-8
    handler, calls = _file_server(data)

    async with Client(_server(handler)) as client:
        result = await client.call_tool(
            "download_task_run_artifact", {**ARGS, "range_header": "bytes=2-5"}
        )

    out = _download_result(result)
    assert calls[0][0].endswith("/task_runs/tr/artifacts/download?filename=f")
    assert calls[0][1] == "bytes=2-5"
    assert base64.b64decode(out["content"]) == data[2:6]
    assert out["encoding"] == "base64"
    assert out["content_range"] == "bytes 2-5/256"


@pytest.mark.parametrize(
    "data",
    [
        ("line é ✓ 🚀\n" * 20_000).encode(),
        (("x" * (CHUNK_BYTES - 1) + "🚀\n") * 5).encode(),  # a character on every boundary
        ('\x1b[32mOK\x1b[0m\t"done"\n' * 10_000).encode(),  # heavy JSON escaping
        bytes(range(256)) * 400,  # binary
    ],
)
async def test_download_reads_a_whole_file_exactly_by_advancing_the_range(data):
    async with Client(_server(_file_server(data)[0])) as client:
        assert await _read_all(client, "download_task_run_log") == data


async def test_download_max_bytes_allows_a_bulk_read():
    data = b"x" * (2 * 1024 * 1024)
    async with Client(_server(_file_server(data)[0])) as client:
        result = await client.call_tool(
            "download_task_run_artifact", {**ARGS, "max_bytes": MAX_DOWNLOAD_BYTES}
        )

    assert _download_result(result)["size_bytes"] == len(data)


async def test_download_refuses_a_response_that_ignores_the_range():
    handler, _ = _file_server(b"x" * 10, honour_range=False)
    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="ignored the requested range"):
            await client.call_tool("download_task_run_log", ARGS)


@pytest.mark.parametrize(
    ("range_header", "expected"),
    [
        ("bytes=-65536", f"bytes=-{CHUNK_BYTES}"),
        ("bytes=100-", f"bytes=100-{100 + CHUNK_BYTES - 1}"),
        ("bytes=100-200", "bytes=100-200"),
        ("bytes=100-999999", f"bytes=100-{100 + CHUNK_BYTES - 1}"),
    ],
)
async def test_download_narrows_a_range_to_max_bytes(range_header, expected):
    handler, calls = _file_server(b"x" * 100_000)
    async with Client(_server(handler)) as client:
        await client.call_tool("download_task_run_log", {**ARGS, "range_header": range_header})

    assert calls[0][1] == expected


@pytest.mark.parametrize("range_header", ["bytes=0-1,5-99999", "bytes=-", "items=0-5"])
async def test_download_refuses_a_range_it_cannot_narrow(range_header):
    handler, calls = _file_server(b"x" * 100)
    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="one range"):
            await client.call_tool("download_task_run_log", {**ARGS, "range_header": range_header})

    assert calls == []


@pytest.mark.parametrize("range_header", [None, "bytes=-25000"])
async def test_download_empty_file_returns_empty_content_for_its_start_or_end(range_header):
    async with Client(_server(_file_server(b"")[0])) as client:
        result = await client.call_tool(
            "download_task_run_log", {**ARGS, "range_header": range_header}
        )

    assert _download_result(result)["content"] == ""


async def test_download_max_bytes_below_one_still_reads_a_byte():
    handler, calls = _file_server(b"hello")
    async with Client(_server(handler)) as client:
        result = await client.call_tool("download_task_run_log", {**ARGS, "max_bytes": 0})

    assert calls[0][1] == "bytes=0-0"
    assert _download_result(result)["content"] == "h"


@pytest.mark.parametrize("tool_name", DOWNLOAD_TOOLS)
async def test_download_payload_is_structured_and_not_repeated_as_text(tool_name):
    async with Client(_server(_file_server(b"x" * 1024)[0])) as client:
        result = await client.call_tool(tool_name, ARGS)

    assert result.structured_content["content"] == "x" * 1024
    [block] = result.content
    assert "x" * 100 not in block.text
    assert len(block.text) < 200


async def test_download_http_error_raises_tool_error():
    def handler(request):
        return httpx.Response(404, content=b"not found")

    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="HTTP 404"):
            await client.call_tool("download_task_run_log", ARGS)


async def test_download_range_past_the_end_returns_nothing_through_the_error_hook():
    os.environ["ORCHESTRA_API_KEY"] = "test-api-key"
    client = build_http_client("https://example.com/api/engine")
    client._transport = httpx.MockTransport(_file_server(b"short")[0])
    server = FastMCP("test")
    register_handwritten(server, client, "https://stage.getorchestra.io")

    async with Client(server) as mcp:
        result = await mcp.call_tool("download_task_run_log", {**ARGS, "range_header": "bytes=99-"})

    assert _download_result(result)["content"] == ""


# --- composite triage tools ---
#
# These go through build_http_client so the error-raising response hook is in place,
# which is what makes an HTTP failure inside a digest an OrchestraAPIError.

TASK_ANOMALY = {
    "a-1": {
        "type": "task_duration_above_baseline",
        "data": {
            "percentageAboveBaseline": 340,
            "medianSeconds": 60,
            "observedSeconds": 264,
            "thresholdSeconds": 120,
            "comparedRuns": 14,
        },
    }
}


def _page(results, total=None, page=1):
    return {
        "page": page,
        "pageSize": len(results),
        "total": len(results) if total is None else total,
        "results": results,
    }


def _one(results):
    """A single-record response, written like the _page fixture it replaces."""
    return results[0]


def _triage_server(routes, ui_base_url="https://app.getorchestra.io"):
    """Serve each request from the first route whose pattern matches its path.

    Routes are regexes against the request path — order them specific-first, since
    e.g. ``/task_runs$`` also matches a pipeline run's task runs. A route value is a
    payload to serialize as JSON, or a callable taking the request and returning
    either a payload or an ``httpx.Response``.
    """
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        for pattern, route in routes.items():
            if re.search(pattern, request.url.path):
                payload = route(request) if callable(route) else route
                if isinstance(payload, httpx.Response):
                    return payload
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"detail": f"unrouted path {request.url.path}"})

    os.environ["ORCHESTRA_API_KEY"] = "test-api-key"
    client = build_http_client("https://example.com/api/engine")
    client._transport = httpx.MockTransport(handler)
    server = FastMCP("test")
    register_handwritten(server, client, ui_base_url)
    return server, requests


def _params(requests, pattern):
    return [dict(r.url.params) for r in requests if re.search(pattern, r.url.path)]


def _assert_widest_window(params):
    # Without time_from/time_to the API falls back to the last 24 hours.
    span = datetime.fromisoformat(params["time_to"]) - datetime.fromisoformat(params["time_from"])
    assert timedelta(hours=MAX_WINDOW_HOURS - 1) < span < timedelta(hours=MAX_WINDOW_HOURS)


async def test_whats_broken_joins_failed_tasks_onto_their_pipeline_runs():
    server, requests = _triage_server(
        {
            r"/pipeline_runs$": _page(
                [
                    {
                        "id": "run-1",
                        "pipelineId": "pipe-1",
                        "pipelineName": "nightly",
                        "runStatus": "FAILED",
                        "envName": "Production",
                        "message": "1 task failed",
                    }
                ]
            ),
            r"/task_runs$": _page(
                [
                    {
                        "id": "tr-1",
                        "pipelineRunId": "run-1",
                        "taskName": "load_orders",
                        "taskId": "load_orders",
                        "integration": "SNOWFLAKE",
                        "status": "FAILED",
                        "message": "table not found",
                        "externalMessage": "SQL compilation error",
                        "platformLink": "https://snowflake.example/q/1",
                        "anomalies": TASK_ANOMALY,
                    },
                    {
                        "id": "tr-2",
                        "pipelineRunId": "other-run",
                        "taskName": "unrelated",
                        "taskId": "unrelated",
                        "status": "FAILED",
                    },
                ]
            ),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {})

    assert result.data["failingRunCount"] == 1
    assert result.data["truncated"] is False
    failure = result.data["failures"][0]
    assert failure["pipeline"] == "nightly"
    assert failure["environment"] == "Production"
    assert failure["lineageUrl"] == "https://app.getorchestra.io/pipeline-runs/run-1/lineage"
    assert failure["failedTaskCount"] == 1  # tr-2 belongs to a different pipeline run
    task = failure["failedTasks"][0]
    assert task["taskRunId"] == "tr-1"
    assert task["externalMessage"] == "SQL compilation error"
    assert task["anomalies"][0]["data"]["percentageAboveBaseline"] == 340


async def test_whats_broken_asks_for_a_bounded_window_without_superseded_attempts():
    server, requests = _triage_server(
        {
            r"/pipeline_runs$": _page([{"id": "run-1", "pipelineId": "pipe-1"}]),
            r"/task_runs$": _page([]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {"window_hours": 24 * 30})

    assert result.data["window"]["hours"] == MAX_WINDOW_HOURS  # a month is clamped to 7 days
    run_params = _params(requests, r"/pipeline_runs$")[0]
    span = datetime.fromisoformat(run_params["time_to"]) - datetime.fromisoformat(
        run_params["time_from"]
    )
    assert span < timedelta(hours=MAX_WINDOW_HOURS)  # never lands on the API's own boundary
    assert run_params["status"] == "FAILED,WARNING"

    task_params = _params(requests, r"/public/task_runs$")[0]
    assert task_params["include_superseded"] == "false"
    assert task_params["pipeline_ids"] == "pipe-1"


async def test_whats_broken_pages_pipeline_runs_internally():
    def pipeline_runs(request):
        page = int(request.url.params["page"])
        return _page([{"id": f"run-{page}", "pipelineId": "pipe-1"}], total=2, page=page)

    server, requests = _triage_server(
        {r"/pipeline_runs$": pipeline_runs, r"/task_runs$": _page([])}
    )

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {})

    assert [f["pipelineRunId"] for f in result.data["failures"]] == ["run-1", "run-2"]
    assert [p["page"] for p in _params(requests, r"/pipeline_runs$")] == ["1", "2"]


async def test_whats_broken_reports_nothing_broken_without_a_task_run_lookup():
    server, requests = _triage_server({r"/pipeline_runs$": _page([])})

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {})

    assert result.data["failures"] == []
    assert result.data["failingRunCount"] == 0
    assert _params(requests, r"/public/task_runs$") == []


async def test_whats_broken_accepts_an_environment_name():
    server, requests = _triage_server(
        {
            r"/environments$": [{"environmentId": "env-1", "name": "Production"}],
            r"/pipeline_runs$": _page([]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {"environment": "production"})

    assert result.data["environment"] == "Production"
    assert _params(requests, r"/pipeline_runs$")[0]["environments"] == "env-1"


async def test_whats_broken_lists_environments_when_the_name_is_unknown():
    server, _ = _triage_server({r"/environments$": [{"environmentId": "env-1", "name": "Prod"}]})

    async with Client(server) as client:
        with pytest.raises(ToolError, match="Available: Prod"):
            await client.call_tool("whats_broken", {"environment": "Staging"})


async def test_whats_broken_explains_a_403_from_the_metadata_api():
    server, _ = _triage_server(
        {r"/pipeline_runs$": lambda request: httpx.Response(403, json={"detail": "Forbidden"})}
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="Metadata API may not be enabled"):
            await client.call_tool("whats_broken", {})


async def test_diagnose_gathers_upstream_statuses_log_tail_and_artifacts():
    server, requests = _triage_server(
        {
            r"/pipeline_runs/[^/]+/task_runs$": _page(
                [
                    {
                        "id": "tr-0",
                        "taskId": "extract",
                        "taskName": "extract",
                        "status": "SUCCEEDED",
                    },
                    {"id": "tr-1", "taskId": "load", "taskName": "load", "status": "FAILED"},
                ]
            ),
            r"/public/task_runs/[^/]+$": _one(
                [
                    {
                        "id": "tr-1",
                        "pipelineRunId": "run-1",
                        "pipelineId": "pipe-1",
                        "taskName": "load",
                        "taskId": "load",
                        "integration": "SNOWFLAKE",
                        "status": "FAILED",
                        "message": "table not found",
                        "taskParameters": {"warehouse": "WH"},
                        "runParameters": {"date": "2026-09-07"},
                        "dependsOn": ["extract", "vanished"],
                        "startedAt": "2026-09-07T01:00:00+00:00",
                        "completedAt": "2026-09-07T01:02:30+00:00",
                    }
                ]
            ),
            r"/logs/download$": lambda request: httpx.Response(200, content=b"line one\nboom"),
            r"/logs$": {
                "filenames": ["attempt-1.log", "attempt-2.log"],
                "files": {
                    "attempt-1.log": {"attemptNumber": 1},
                    "attempt-2.log": {"attemptNumber": 2},
                },
            },
            r"/artifacts$": {"filenames": ["run_results.json"]},
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-1"})

    assert result.data["taskRun"]["durationSeconds"] == 150
    assert result.data["taskParameters"] == {"warehouse": "WH"}
    assert result.data["upstream"] == [
        {"taskId": "extract", "task": "extract", "status": "SUCCEEDED"},
        {"taskId": "vanished"},
    ]
    assert result.data["logTail"]["filename"] == "attempt-2.log"  # newest attempt
    assert result.data["logTail"]["tail"] == "line one\nboom"
    assert result.data["logTail"]["truncated"] is False
    assert result.data["artifacts"] == ["run_results.json"]
    assert result.data["lineageUrl"].endswith("/pipeline-runs/run-1/lineage")

    download = next(r for r in requests if r.url.path.endswith("/logs/download"))
    assert download.headers["Range"] == f"bytes=-{LOG_TAIL_BYTES}"
    assert dict(download.url.params)["filename"] == "attempt-2.log"
    assert _params(requests, r"/public/task_runs$") == []  # looked up by ID, no window


async def test_diagnose_reports_an_unknown_task_run_id():
    server, _ = _triage_server(
        {r"/public/task_runs/[^/]+$": lambda request: httpx.Response(404, json={"detail": "x"})}
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="No task run found with ID tr-1"):
            await client.call_tool("diagnose", {"task_run_id": "tr-1"})


async def test_diagnose_survives_a_log_download_failure():
    server, _ = _triage_server(
        {
            r"/pipeline_runs/[^/]+/task_runs$": _page([]),
            r"/public/task_runs/[^/]+$": _one(
                [{"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"}]
            ),
            r"/logs/download$": lambda request: httpx.Response(416, content=b""),
            r"/logs$": {"filenames": ["attempt-1.log"], "files": {}},
            r"/artifacts$": {"filenames": []},
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-1"})

    assert "416" in result.data["logTail"]["unavailable"]
    assert result.data["taskRun"]["taskRunId"] == "tr-1"


async def test_pipeline_context_summarises_runs_and_integrations_for_an_alias():
    definition = {
        "version": "v1",
        "name": "nightly",
        "pipeline": {
            "group_a": {
                "tasks": {"t1": {"integration": "DBT_CORE"}, "t2": {"integration": "SNOWFLAKE"}}
            },
            "standalone": {"integration": "PYTHON"},
        },
    }
    server, requests = _triage_server(
        {
            r"/pipelines/data$": definition,
            r"/public/pipeline$": {
                "id": "pipe-1",
                "name": "nightly",
                "alias": "nightly",
                "paused": False,
            },
            r"/pipeline_runs$": _page(
                [
                    {
                        "id": "run-1",
                        "runStatus": "SUCCEEDED",
                        "startedAt": "2026-09-07T01:00:00+00:00",
                        "completedAt": "2026-09-07T01:01:00+00:00",
                    },
                    {
                        "id": "run-2",
                        "runStatus": "SUCCEEDED",
                        "startedAt": "2026-09-06T01:00:00+00:00",
                        "completedAt": "2026-09-06T01:05:00+00:00",
                    },
                    {
                        "id": "run-3",
                        "runStatus": "FAILED",
                        "startedAt": "2026-09-05T01:00:00+00:00",
                        "completedAt": "2026-09-05T02:00:00+00:00",
                    },
                ]
            ),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("pipeline_context", {"pipeline_id_or_alias": "nightly"})

    assert result.data["integrations"] == ["DBT_CORE", "PYTHON", "SNOWFLAKE"]
    assert result.data["definition"] == definition
    assert result.data["pipeline"]["paused"] is False
    # median over the succeeded runs only, so the hour-long failure does not skew it
    assert result.data["medianSucceededDurationSeconds"] == 180
    assert _params(requests, r"/public/pipeline$")[0] == {"alias": "nightly"}
    assert _params(requests, r"/pipeline_runs$")[0]["pipeline_ids"] == "pipe-1"
    _assert_widest_window(_params(requests, r"/pipeline_runs$")[0])


async def test_pipeline_context_selects_by_id_when_given_a_uuid():
    pipeline_id = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
    server, requests = _triage_server(
        {
            r"/pipelines/data$": {"pipeline": {}},
            r"/public/pipeline$": {"id": pipeline_id, "name": "nightly"},
            r"/pipeline_runs$": _page([]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("pipeline_context", {"pipeline_id_or_alias": pipeline_id})

    assert result.data["medianSucceededDurationSeconds"] is None
    assert result.data["integrations"] == []
    assert _params(requests, r"/public/pipeline$")[0] == {"pipeline_id": pipeline_id}


@pytest.mark.parametrize(
    "started_at,completed_at",
    [
        (None, "2026-09-07T01:02:30+00:00"),
        ("2026-09-07T01:00:00+00:00", None),
        ("not a timestamp", "2026-09-07T01:02:30+00:00"),
        # One naive, one offset-aware: subtracting these raises rather than failing to parse.
        ("2026-09-07T01:00:00", "2026-09-07T01:02:30Z"),
    ],
)
def test_duration_is_none_when_timestamps_cannot_be_subtracted(started_at, completed_at):
    assert _duration_seconds(started_at, completed_at) is None


async def test_diagnose_bounds_the_log_tail_when_the_range_header_is_ignored():
    whole_log = b"".join(f"line {index}\n".encode() for index in range(20_000))
    assert len(whole_log) > LOG_TAIL_BYTES
    server, _ = _triage_server(
        {
            r"/pipeline_runs/[^/]+/task_runs$": _page([]),
            r"/public/task_runs/[^/]+$": _one(
                [{"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"}]
            ),
            # A server that ignores the suffix range and returns the entire log.
            r"/logs/download$": lambda request: httpx.Response(200, content=whole_log),
            r"/logs$": {"filenames": ["run.log"], "files": {}},
            r"/artifacts$": {"filenames": []},
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-1"})

    tail = result.data["logTail"]["tail"]
    assert result.data["logTail"]["truncated"] is True
    assert len(tail.encode()) <= LOG_TAIL_BYTES
    assert tail.endswith("line 19999\n")


async def test_diagnose_flags_a_truncated_tail_when_the_range_header_is_honoured():
    server, _ = _triage_server(
        {
            r"/pipeline_runs/[^/]+/task_runs$": _page([]),
            r"/public/task_runs/[^/]+$": _one(
                [{"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"}]
            ),
            # A server honouring the suffix range returns exactly the cap, whatever the
            # log's real size, so the tail is the only evidence that it was cut.
            r"/logs/download$": lambda request: httpx.Response(
                206,
                content=b"x" * LOG_TAIL_BYTES,
                headers={"Content-Range": f"bytes 100-{100 + LOG_TAIL_BYTES - 1}/900000"},
            ),
            r"/logs$": {"filenames": ["run.log"], "files": {}},
            r"/artifacts$": {"filenames": []},
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-1"})

    assert result.data["logTail"]["truncated"] is True


async def test_whats_broken_flags_truncation_when_a_run_exceeds_the_per_task_cap():
    failed_tasks = [
        {
            "id": f"tr-{index}",
            "pipelineRunId": "run-1",
            "taskName": f"task-{index}",
            "status": "FAILED",
        }
        for index in range(MAX_FAILED_TASKS_PER_RUN + 3)
    ]
    server, _ = _triage_server(
        {
            r"/pipeline_runs$": _page([{"id": "run-1", "pipelineId": "pipe-1"}]),
            r"/task_runs$": _page(failed_tasks),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("whats_broken", {})

    failure = result.data["failures"][0]
    assert failure["failedTaskCount"] == MAX_FAILED_TASKS_PER_RUN + 3
    assert len(failure["failedTasks"]) == MAX_FAILED_TASKS_PER_RUN
    assert result.data["truncated"] is True  # the dropped tasks are declared


async def test_diagnose_flags_an_unresolved_dependency_from_a_capped_sibling_listing():
    siblings = [
        {"id": f"tr-{index}", "taskId": f"task-{index}", "status": "SUCCEEDED"}
        for index in range(RUN_TASK_RUNS_PAGE_SIZE)
    ]
    server, _ = _triage_server(
        {
            # More task runs in the run than the listing returns, so "extract" is
            # unresolved because of the cap rather than because it does not exist.
            r"/pipeline_runs/[^/]+/task_runs$": _page(siblings, total=MAX_SIBLING_TASK_RUNS + 50),
            r"/public/task_runs/[^/]+$": _one(
                [
                    {
                        "id": "tr-x",
                        "pipelineRunId": "run-1",
                        "taskName": "load",
                        "dependsOn": ["extract"],
                    }
                ]
            ),
            r"/logs$": {"filenames": []},
            r"/artifacts$": {"filenames": []},
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-x"})

    assert result.data["upstream"] == [{"taskId": "extract"}]
    assert result.data["upstreamTruncated"] is True


async def test_diagnose_bounds_a_huge_parameter_value_and_caps_the_artifact_list():
    script = "print('x')\n" * 5_000
    server, _ = _triage_server(
        {
            r"/pipeline_runs/[^/]+/task_runs$": _page([]),
            r"/public/task_runs/[^/]+$": _one(
                [
                    {
                        "id": "tr-1",
                        "pipelineRunId": "run-1",
                        "taskName": "load",
                        "taskParameters": {"command": script, "warehouse": "WH"},
                    }
                ]
            ),
            r"/logs$": {"filenames": []},
            r"/artifacts$": {
                "filenames": [f"artifact-{index}.json" for index in range(MAX_ARTIFACT_NAMES + 20)]
            },
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("diagnose", {"task_run_id": "tr-1"})

    command = result.data["taskParameters"]["command"]
    assert len(command) < len(script)
    assert command.endswith(f"({len(script)} chars)")
    assert result.data["taskParameters"]["warehouse"] == "WH"  # structure survives
    assert len(result.data["artifacts"]) == MAX_ARTIFACT_NAMES
    assert result.data["artifactCount"] == MAX_ARTIFACT_NAMES + 20


# --- account selection ---

ACCOUNT_ID = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"

# Every request each tool can make, so the calls below reach every call site.
ACCOUNT_ROUTES = {
    r"/environments$": [{"environmentId": "env-1", "name": "Production"}],
    r"/pipeline_runs/[^/]+/task_runs$": _page([]),
    r"/pipeline_runs$": _page([{"id": "run-1", "pipelineId": "pipe-1"}]),
    r"/public/task_runs/[^/]+$": {"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"},
    r"/task_runs$": _page([{"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"}]),
    r"/download$": lambda request: httpx.Response(
        206, content=b"data", headers={"Content-Range": "bytes 0-3/4"}
    ),
    r"/logs$": {"filenames": ["run.log"], "files": {}},
    r"/artifacts$": {"filenames": []},
    r"/pipelines/data$": {"pipeline": {}},
    r"/public/pipeline$": {"id": "pipe-1", "name": "nightly"},
    r"/pipelines/schema$": {"valid": True},
    r"/connection$": {"connected": False},
    r"/outposts/prod/actions(/act_1)?$": {"id": "act_1", "status": "succeeded"},
    r"/outposts/prod$": {"alias": "prod", "action_types": [{"name": "std.command.run"}]},
    r"/outposts$": {"worker_url": "https://relay", "outposts": []},
}

ACCOUNT_TOOL_CALLS = {
    "whats_broken": {"environment": "Production"},
    "diagnose": {"task_run_id": "tr-1"},
    "pipeline_context": {"pipeline_id_or_alias": "nightly"},
    "download_task_run_log": {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "a.log"},
    "download_task_run_artifact": {
        "pipeline_run_id": "pr",
        "task_run_id": "tr",
        "filename": "manifest.json",
    },
    "validate_pipeline": {"pipeline_definition": {"version": "v1", "name": "demo"}},
    "get_workspace_git_connection": {},
    "list_outposts": {},
    "run_outpost_action": {"outpost_alias": "prod", "action_type": "std.command.run", "input": {}},
    "get_outpost_action": {"outpost_alias": "prod", "action_id": "act_1"},
    "get_outpost_action_type": {"outpost_alias": "prod", "action_type": "std.command.run"},
}

# Hand-written tools that never call the Orchestra API, so have no account to select.
NO_API_TOOLS = {"get_pipeline_run_lineage_url"}


async def test_every_api_calling_handwritten_tool_declares_account_id():
    server, _ = _triage_server({})

    async with Client(server) as client:
        tools = await client.list_tools()

    api_tools = {tool.name for tool in tools} - NO_API_TOOLS
    assert api_tools == set(ACCOUNT_TOOL_CALLS)
    for tool in tools:
        if tool.name in api_tools:
            assert "account_id" in tool.inputSchema["properties"], tool.name


@pytest.mark.parametrize("tool_name", sorted(ACCOUNT_TOOL_CALLS))
async def test_account_id_is_forwarded_on_every_request(tool_name):
    server, requests = _triage_server(ACCOUNT_ROUTES)

    async with Client(server) as client:
        await client.call_tool(
            tool_name, {**ACCOUNT_TOOL_CALLS[tool_name], "account_id": ACCOUNT_ID}
        )

    assert requests
    for request in requests:
        assert request.headers.get("X-Orchestra-Account-Id") == ACCOUNT_ID, request.url.path


@pytest.mark.parametrize("tool_name", sorted(ACCOUNT_TOOL_CALLS))
async def test_omitted_account_id_sends_no_header(tool_name):
    server, requests = _triage_server(ACCOUNT_ROUTES)

    async with Client(server) as client:
        await client.call_tool(tool_name, ACCOUNT_TOOL_CALLS[tool_name])

    assert requests
    assert all("X-Orchestra-Account-Id" not in request.headers for request in requests)


async def test_account_id_that_is_not_a_uuid4_is_rejected_before_any_request():
    server, requests = _triage_server(ACCOUNT_ROUTES)

    async with Client(server) as client:
        with pytest.raises(ToolError, match="account_id"):
            await client.call_tool("diagnose", {"task_run_id": "tr-1", "account_id": "acme"})

    assert requests == []


# --- git connection ---


async def test_git_connection_reports_provider_and_drops_empty_details():
    server, _ = _triage_server(
        {
            r"^/api/gitbridge/public/connection$": {
                "connected": True,
                "git_source": "GITHUB",
                "created_at": "2026-11-01T00:00:00Z",
                "github_org": None,
            },
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("get_workspace_git_connection", {})

    assert result.structured_content == {"connected": True, "provider": "GITHUB"}


async def test_git_connection_keeps_connected_when_unlinked():
    server, _ = _triage_server({r"/connection$": {"connected": False}})

    async with Client(server) as client:
        result = await client.call_tool("get_workspace_git_connection", {})

    assert result.structured_content == {"connected": False}


# --- outposts ---

RELAY_PATH = "/api/relay/requester/v1"

COMMAND_RUN = {
    "name": "std.command.run",
    "version": 1,
    "title": "Run a command",
    "description": "Runs a shell command.",
    "workbench": "none",
    "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
    "output_schema": None,
    "secrets": None,
    "env_secrets": False,
}
OUTPOST_DETAIL = {
    "alias": "prod",
    "display_name": "Prod",
    "description": None,
    "kind": "server",
    "worker_url": "wss://relay",
    "online_workers": [{"worker_id": "w1"}, {"worker_id": "w2"}],
    "manifest_hash": "abc",
    "action_types": [COMMAND_RUN],
    "workbench_templates": [],
    "default_template": None,
}


async def test_list_outposts_lists_each_outposts_action_types_without_the_worker_url():
    prod = {"alias": "prod", "display_name": "Prod", "online_workers": 1}
    server, requests = _triage_server(
        {
            rf"^{RELAY_PATH}/outposts$": {"worker_url": "wss://relay", "outposts": [prod]},
            rf"^{RELAY_PATH}/outposts/prod$": OUTPOST_DETAIL,
        },
        ui_base_url="https://dev.getorchestra.io",
    )

    async with Client(server) as client:
        result = await client.call_tool("list_outposts", {})

    assert result.structured_content == {
        "outposts": [{**prod, "action_types": ["std.command.run"]}]
    }
    assert str(requests[0].url) == f"https://dev.getorchestra.io{RELAY_PATH}/outposts"
    assert all(r.headers["Authorization"] == "Bearer test-api-key" for r in requests)


async def test_list_outposts_still_lists_an_outpost_whose_lookup_fails():
    outposts = [{"alias": "prod"}, {"alias": "broken"}]
    server, _ = _triage_server(
        {
            r"/outposts$": {"worker_url": "wss://relay", "outposts": outposts},
            r"/outposts/prod$": OUTPOST_DETAIL,
            r"/outposts/broken$": httpx.Response(500, json={"detail": "boom"}),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("list_outposts", {})

    assert result.structured_content == {
        "outposts": [
            {"alias": "prod", "action_types": ["std.command.run"]},
            {"alias": "broken", "action_types_error": "500: boom"},
        ]
    }


async def test_list_outposts_looks_the_outposts_up_at_the_same_time():
    outposts = [{"alias": f"o{i}"} for i in range(3)]
    in_flight = 0
    most_in_flight = 0

    async def detail(request):
        nonlocal in_flight, most_in_flight
        in_flight += 1
        most_in_flight = max(most_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return httpx.Response(200, json={"action_types": []})

    async def handler(request):
        if request.url.path.endswith("/outposts"):
            return httpx.Response(200, json={"worker_url": "w", "outposts": outposts})
        return await detail(request)

    os.environ["ORCHESTRA_API_KEY"] = "test-api-key"
    client = build_http_client("https://example.com/api/engine")
    client._transport = httpx.MockTransport(handler)
    server = FastMCP("test")
    register_handwritten(server, client, "https://app.getorchestra.io")

    async with Client(server) as mcp:
        await mcp.call_tool("list_outposts", {})

    assert most_in_flight == len(outposts)


async def test_run_outpost_action_posts_the_action_and_returns_the_relays_answer():
    action = {"id": "act_1", "status": "succeeded", "result": {"output": {"exit_code": 0}}}
    server, requests = _triage_server({rf"^{RELAY_PATH}/outposts/my box/actions$": action})

    async with Client(server) as client:
        result = await client.call_tool(
            "run_outpost_action",
            {
                "outpost_alias": "my box",
                "action_type": "std.command.run",
                "input": {"command": "ls"},
            },
        )

    assert result.structured_content == action
    (request,) = requests
    assert request.method == "POST"
    assert request.url.raw_path.startswith(f"{RELAY_PATH}/outposts/my%20box/actions".encode())
    assert request.url.params["wait"] == "25"
    assert json.loads(request.content) == {"type": "std.command.run", "input": {"command": "ls"}}


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (403, {"detail": "Forbidden"}, "403: Forbidden"),
        (404, {"detail": "Not Found"}, "404: Not Found"),
        (409, {"code": "outpost_offline", "message": "Outpost prod is offline"}, "offline"),
    ],
)
async def test_run_outpost_action_returns_the_relays_refusal_as_a_tool_error(status, body, message):
    server, _ = _triage_server({r"/actions$": httpx.Response(status, json=body)})

    async with Client(server) as client:
        with pytest.raises(ToolError, match=message) as raised:
            await client.call_tool(
                "run_outpost_action",
                {"outpost_alias": "prod", "action_type": "std.command.run", "input": {}},
            )

    # The engine API's hints (API keys, the Metadata API) don't apply to the relay
    assert "Metadata API" not in str(raised.value)


async def test_get_outpost_action_reads_the_action_waiting_for_it():
    action = {"id": "act_1", "status": "running"}
    server, requests = _triage_server({rf"^{RELAY_PATH}/outposts/prod/actions/act_1$": action})

    async with Client(server) as client:
        result = await client.call_tool(
            "get_outpost_action", {"outpost_alias": "prod", "action_id": "act_1"}
        )

    assert result.structured_content == action
    assert requests[0].url.params["wait"] == "25"


async def test_get_outpost_action_returns_the_relays_refusal_as_a_tool_error():
    server, _ = _triage_server({r"/act_1$": httpx.Response(403, json={"detail": "Forbidden"})})

    async with Client(server) as client:
        with pytest.raises(ToolError, match="403: Forbidden"):
            await client.call_tool(
                "get_outpost_action", {"outpost_alias": "prod", "action_id": "act_1"}
            )


async def test_outpost_tools_keep_the_credential_hint_on_a_401():
    server, _ = _triage_server(
        {r"/outposts$": httpx.Response(401, json={"detail": "Unauthorized"})}
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="401: Unauthorized — The Orchestra API key"):
            await client.call_tool("list_outposts", {})


async def test_get_outpost_action_type_returns_the_types_schemas():
    server, _ = _triage_server({rf"^{RELAY_PATH}/outposts/prod$": OUTPOST_DETAIL})

    async with Client(server) as client:
        result = await client.call_tool(
            "get_outpost_action_type", {"outpost_alias": "prod", "action_type": "std.command.run"}
        )

    assert result.structured_content == COMMAND_RUN


async def test_get_outpost_action_type_names_a_type_the_outpost_lacks():
    server, _ = _triage_server({rf"^{RELAY_PATH}/outposts/prod$": OUTPOST_DETAIL})

    async with Client(server) as client:
        with pytest.raises(ToolError, match="offers no action type mcp.git.log"):
            await client.call_tool(
                "get_outpost_action_type", {"outpost_alias": "prod", "action_type": "mcp.git.log"}
            )
