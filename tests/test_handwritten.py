import base64
import os
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from orchestramcp.client import build_http_client
from orchestramcp.handwritten import (
    LOG_TAIL_BYTES,
    MAX_ARTIFACT_NAMES,
    MAX_DOWNLOAD_BYTES,
    MAX_FAILED_TASKS_PER_RUN,
    MAX_SIBLING_TASK_RUNS,
    MAX_WINDOW_HOURS,
    RUN_TASK_RUNS_PAGE_SIZE,
    _critical_path,
    _duration_seconds,
    _profile,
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


async def test_download_log_base64_encodes_with_range():
    calls = []

    def handler(request):
        calls.append((str(request.url), request.headers.get("Range")))
        return httpx.Response(200, content=b"hello logs")

    async with Client(_server(handler)) as client:
        result = await client.call_tool(
            "download_task_run_log",
            {
                "pipeline_run_id": "pr",
                "task_run_id": "tr",
                "filename": "run.log",
                "range_header": "bytes=-10",
            },
        )

    data = _download_result(result)
    assert data["content"] == base64.b64encode(b"hello logs").decode()
    assert data["encoding"] == "base64"
    url, range_header = calls[0]
    assert url.endswith(
        "/api/engine/public/pipeline_runs/pr/task_runs/tr/logs/download?filename=run.log"
    )
    assert range_header == "bytes=-10"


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
        assert set(schema["required"]) == {"filename", "content", "encoding", "size_bytes"}


@pytest.mark.parametrize("tool_name", DOWNLOAD_TOOLS)
async def test_download_payload_is_structured_and_not_repeated_as_text(tool_name):
    payload = b"x" * 1024
    async with Client(_server(lambda request: httpx.Response(200, content=payload))) as client:
        result = await client.call_tool(
            tool_name, {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "out.bin"}
        )

    encoded = base64.b64encode(payload).decode()
    assert result.structured_content == {
        "filename": "out.bin",
        "content": encoded,
        "encoding": "base64",
        "size_bytes": len(payload),
        "content_range": None,
    }
    assert result.data.content == encoded
    [block] = result.content
    assert "out.bin" in block.text
    assert str(len(payload)) in block.text
    assert encoded not in block.text
    assert len(block.text) < 200


async def test_download_artifact_hits_artifacts_path():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b"data")

    async with Client(_server(handler)) as client:
        result = await client.call_tool(
            "download_task_run_artifact",
            {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "manifest.json"},
        )

    assert _download_result(result)["content"] == base64.b64encode(b"data").decode()
    assert calls[0].endswith("/task_runs/tr/artifacts/download?filename=manifest.json")


async def test_download_over_cap_errors_with_range_guidance():
    def handler(request):
        return httpx.Response(200, content=b"x" * (MAX_DOWNLOAD_BYTES + 1))

    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="range_header"):
            await client.call_tool(
                "download_task_run_artifact",
                {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "manifest.json"},
            )


async def test_download_artifact_forwards_range_and_returns_content_range():
    calls = []

    def handler(request):
        calls.append(request.headers.get("Range"))
        return httpx.Response(206, content=b"2345", headers={"Content-Range": "bytes 2-5/10"})

    async with Client(_server(handler)) as client:
        result = await client.call_tool(
            "download_task_run_artifact",
            {
                "pipeline_run_id": "pr",
                "task_run_id": "tr",
                "filename": "manifest.json",
                "range_header": "bytes=2-5",
            },
        )

    data = _download_result(result)
    assert calls[0] == "bytes=2-5"
    assert base64.b64decode(data["content"]) == b"2345"
    assert data["size_bytes"] == 4
    assert data["content_range"] == "bytes 2-5/10"


async def test_download_http_error_raises_tool_error():
    def handler(request):
        return httpx.Response(404, content=b"not found")

    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="HTTP 404"):
            await client.call_tool(
                "download_task_run_log",
                {"pipeline_run_id": "pr", "task_run_id": "tr", "filename": "missing.log"},
            )


async def test_download_unsatisfiable_range_raises_tool_error_with_hint():
    def handler(request):
        return httpx.Response(416, content=b"")

    async with Client(_server(handler)) as client:
        with pytest.raises(ToolError, match="not satisfiable"):
            await client.call_tool(
                "download_task_run_log",
                {
                    "pipeline_run_id": "pr",
                    "task_run_id": "tr",
                    "filename": "run.log",
                    "range_header": "bytes=99999999-",
                },
            )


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
    r"/pipeline_runs/run-p/task_runs$": _page(
        [
            {
                "id": "tr-p",
                "taskId": "load",
                "pipelineId": "pipe-1",
                "startedAt": "2026-12-05T05:00:00",
                "status": "RUNNING",
            }
        ]
    ),
    r"/pipeline_runs/[^/]+/task_runs$": _page([]),
    r"/operations$": _page([{"id": "op-1", "operationDuration": 1}]),
    r"/pipeline_runs$": _page([{"id": "run-1", "pipelineId": "pipe-1"}]),
    r"/public/task_runs/[^/]+$": {"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"},
    r"/task_runs$": _page([{"id": "tr-1", "pipelineRunId": "run-1", "taskName": "load"}]),
    r"/download$": lambda request: httpx.Response(200, content=b"data"),
    r"/logs$": {"filenames": ["run.log"], "files": {}},
    r"/artifacts$": {"filenames": []},
    r"/pipelines/data$": {"pipeline": {}},
    r"/public/pipeline$": {"id": "pipe-1", "name": "nightly"},
    r"/pipelines/schema$": {"valid": True},
    r"/connection$": {"connected": False},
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
    "profile_run": {"pipeline_run_id": "run-p"},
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


def test_critical_path_follows_the_longest_chain_and_reports_slack():
    durations = {"a": 5, "b": 10, "c": 2, "d": 1}
    depends_on = {"b": ["a"], "c": ["a"], "d": ["b", "c", "outside_the_set"]}

    path, slack, fan_out = _critical_path(durations, depends_on)

    assert path == ["a", "b", "d"]
    assert slack == {"a": 0, "b": 0, "c": 8, "d": 0}
    assert fan_out["a"] == 2


def test_critical_path_gives_up_on_a_cycle():
    assert _critical_path({"a": 1, "b": 1}, {"a": ["b"], "b": ["a"]}) == ([], {}, {})


def _task_run(
    task_id, seconds, depends_on=(), start="2026-12-05T05:00:00+00:00", pipeline_run_id="run-1"
):
    started = datetime.fromisoformat(start)
    return {
        "id": f"tr-{task_id}",
        "pipelineId": "pipe-1",
        "pipelineRunId": pipeline_run_id,
        "taskId": task_id,
        "taskName": task_id,
        "integration": "DBT_CORE" if task_id == "dbt" else "FIVETRAN",
        "status": "SUCCEEDED",
        "startedAt": started.isoformat(),
        "completedAt": (started + timedelta(seconds=seconds)).isoformat(),
        "dependsOn": list(depends_on),
    }


def _operation(op_id, seconds, depends_on=(), op_type="MATERIALISATION", status="SUCCEEDED"):
    return {
        "id": op_id,
        "operationName": op_id,
        "externalId": f"model.proj.{op_id}",
        "operationType": op_type,
        "operationStatus": status,
        "message": "Succeeded" if status == "SUCCEEDED" else "Got 3 results",
        "externalDetail": "select * from a_very_long_compiled_query",
        "operationDuration": seconds,
        "startedAt": "2026-12-05T05:10:00+00:00",
        "completedAt": "2026-12-05T05:20:00+00:00",
        "dependencies": list(depends_on),
    }


async def test_profile_run_profiles_tasks_and_the_critical_path_tasks_operations():
    server, requests = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page(
                [
                    _task_run("ingest", 600),
                    _task_run("dbt", 1200, ["ingest"], start="2026-12-05T05:10:00+00:00"),
                    _task_run("side", 60),
                ]
            ),
            r"/task_runs$": _page(
                [
                    _task_run("dbt", 900, pipeline_run_id="old-1"),
                    _task_run("dbt", 1000, pipeline_run_id="old-2"),
                    # The profiled run itself is never part of its own baseline.
                    _task_run("dbt", 5000),
                ]
            ),
            r"/operations$": lambda request: (
                _page(
                    [
                        _operation("stg", 100),
                        _operation("fct", 500, ["stg"]),
                        _operation("dim", 50, ["stg"]),
                        _operation("t_fct", 1, ["fct"], "TEST", "FAILED"),
                    ]
                )
                if request.url.params["task_run_id"] == "tr-dbt"
                else _page([])
            ),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    data = result.data
    tasks = data["tasks"]
    assert [node["id"] for node in tasks["criticalPath"]] == ["tr-ingest", "tr-dbt"]
    assert tasks["criticalPathSeconds"] == 1800
    assert tasks["wallClockSeconds"] == 1800
    dbt = next(row for row in tasks["slowest"] if row["id"] == "tr-dbt")
    assert dbt["medianSeconds"] == 950
    assert dbt["onCriticalPath"] is True

    # Only tasks with operations are profiled; ingest returned none.
    [profile] = data["operations"]
    assert profile["task"] == "dbt"
    assert [node["id"] for node in profile["criticalPath"]] == ["stg", "fct", "t_fct"]
    dim = next(row for row in profile["slowest"] if row["id"] == "dim")
    assert dim["slackSeconds"] == 451
    assert profile["problems"] == [
        {
            "name": "t_fct",
            "externalId": "model.proj.t_fct",
            "type": "TEST",
            "status": "FAILED",
            "message": "Got 3 results",
        }
    ]
    assert "a_very_long_compiled_query" not in str(data)

    # The operations window is anchored on the task run, not the API's last-24h default.
    [params] = [p for p in _params(requests, r"/operations$") if p["task_run_id"] == "tr-dbt"]
    assert params["time_from"].startswith("2026-12-05T04:10")


async def test_profile_run_fetches_operation_pages_up_to_the_total():
    pages_asked = []

    def operations(request):
        page = int(request.url.params["page"])
        pages_asked.append(page)
        return _page([_operation(f"op-{page}", page)], total=250, page=page)

    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([_task_run("dbt", 60)]),
            r"/task_runs$": _page([]),
            r"/operations$": operations,
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    assert sorted(pages_asked) == [1, 2, 3]
    assert result.data["operations"][0]["operationCount"] == 250
    assert result.data["operations"][0]["truncated"] is True


def test_profile_of_untimed_rows_has_no_critical_path_or_slowest():
    # dbt-project-evaluator checks report no durations.
    rows = [{"id": "c1", "name": "fct_too_many_joins"}, {"id": "c2", "dependsOn": ["c1"]}]

    profile, _ = _profile(rows, top=10)

    assert "criticalPath" not in profile
    assert "slowest" not in profile


async def test_profile_run_profiles_critical_path_tasks_beyond_the_displayed_cap():
    # A chain longer than the displayed critical path, its longest task at the end.
    chain = [_task_run(f"t{i}", 10, [f"t{i - 1}"] if i else []) for i in range(40)]
    chain[-1] = _task_run("t39", 900, ["t38"])
    profiled = []

    def operations(request):
        profiled.append(request.url.params["task_run_id"])
        return _page([])

    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page(chain),
            r"/task_runs$": _page([]),
            r"/operations$": operations,
        }
    )

    async with Client(server) as client:
        await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    assert profiled[0] == "tr-t39"


async def test_profile_run_refuses_a_task_run_from_another_pipeline_run():
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([_task_run("dbt", 60)]),
            r"/public/task_runs/[^/]+$": {"id": "tr-x", "pipelineRunId": "run-2"},
            r"/task_runs$": _page([]),
        }
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="belongs to pipeline run run-2"):
            await client.call_tool(
                "profile_run", {"pipeline_run_id": "run-1", "task_run_id": "tr-x"}
            )


async def test_profile_run_marks_a_task_run_longer_than_the_window_truncated():
    long_run = _task_run("dbt", 8 * 24 * 3600)
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([long_run]),
            r"/task_runs$": _page([]),
            r"/operations$": _page([_operation("stg", 1)]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    assert result.data["operations"][0]["truncated"] is True


async def test_profile_run_takes_task_history_from_the_week_before_the_run():
    server, requests = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([_task_run("dbt", 60)]),
            r"/task_runs$": _page([]),
            r"/operations$": _page([]),
        }
    )

    async with Client(server) as client:
        await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    [params] = _params(requests, r"/public/task_runs$")
    assert params["time_to"] == "2026-12-05T05:00:00+00:00"
    assert params["time_from"].startswith("2026-11-28T05:00:01")


async def test_profile_run_counts_a_running_task_so_far_and_marks_its_operations_incomplete():
    running = _task_run(
        "dbt", 0, start=(datetime.now().astimezone() - timedelta(hours=1)).isoformat()
    )
    del running["completedAt"]
    running["status"] = "RUNNING"
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([running, _task_run("done", 60)]),
            r"/task_runs$": _page([]),
            r"/operations$": _page([_operation("stg", 5)]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    dbt = next(row for row in result.data["tasks"]["slowest"] if row["id"] == "tr-dbt")
    assert dbt["running"] is True
    assert 3500 < dbt["seconds"] < 3700
    [profile] = result.data["operations"]
    assert profile["task"] == "dbt"
    assert profile["truncated"] is True


async def test_profile_run_drops_operations_repeated_across_shifted_pages():
    def operations(request):
        page = int(request.url.params["page"])
        # Page 2 repeats page 1's row, as when rows are inserted between requests.
        return _page([_operation("stg", 5)], total=150, page=page)

    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([_task_run("dbt", 60)]),
            r"/task_runs$": _page([]),
            r"/operations$": operations,
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    [profile] = result.data["operations"]
    assert [row["id"] for row in profile["slowest"]] == ["stg"]
    assert profile["secondsByType"]["MATERIALISATION"]["count"] == 1


async def test_profile_run_keeps_task_runs_that_share_a_task_id():
    first = _task_run("iter", 100)
    second = {**_task_run("iter", 300), "id": "tr-iter-2"}
    downstream = _task_run("dbt", 10, ["iter"], start="2026-12-05T05:05:00+00:00")
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([first, second, downstream]),
            r"/task_runs$": _page([]),
            r"/operations$": _page([]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    path = [node["id"] for node in result.data["tasks"]["criticalPath"]]
    assert path == ["tr-iter-2", "tr-dbt"]


async def test_profile_run_reports_an_unknown_task_run_clearly():
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([_task_run("dbt", 60)]),
            r"/public/task_runs/[^/]+$": lambda request: httpx.Response(404, json={}),
            r"/task_runs$": _page([]),
        }
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="No task run found with ID tr-x"):
            await client.call_tool(
                "profile_run", {"pipeline_run_id": "run-1", "task_run_id": "tr-x"}
            )


async def test_profile_run_account_case_reaches_the_operations_fetch():
    server, requests = _triage_server(ACCOUNT_ROUTES)

    async with Client(server) as client:
        await client.call_tool("profile_run", {**ACCOUNT_TOOL_CALLS["profile_run"]})

    # A naive startedAt with no completedAt is a running task; it must be profiled.
    assert _params(requests, r"/operations$")


async def test_profile_run_does_not_count_a_finished_task_without_completed_at_as_running():
    cancelled = _task_run("dbt", 0)
    del cancelled["completedAt"]
    cancelled["status"] = "CANCELLED"
    server, _ = _triage_server(
        {
            r"/pipeline_runs/run-1/task_runs$": _page([cancelled, _task_run("done", 60)]),
            r"/task_runs$": _page([]),
            r"/operations$": _page([_operation("stg", 5)]),
        }
    )

    async with Client(server) as client:
        result = await client.call_tool("profile_run", {"pipeline_run_id": "run-1"})

    tasks = result.data["tasks"]
    assert [node["id"] for node in tasks["criticalPath"]] == ["tr-done"]
    assert "running" not in next(row for row in tasks["slowest"] if row["id"] == "tr-done")
    assert result.data["operations"][0]["truncated"] is False


def test_profile_wall_clock_runs_to_now_while_a_row_is_running():
    started = datetime.now(UTC) - timedelta(minutes=40)
    rows = [
        {
            "id": "ingest",
            "seconds": 300,
            "startedAt": started.isoformat(),
            "completedAt": (started + timedelta(seconds=300)).isoformat(),
        },
        {
            "id": "dbt",
            "seconds": 2100,
            "running": True,
            "dependsOn": ["ingest"],
            "startedAt": (started + timedelta(seconds=300)).isoformat(),
        },
    ]

    profile, _ = _profile(rows, top=10)

    assert 2390 < profile["wallClockSeconds"] < 2410
    assert profile["averageConcurrency"] <= 1.01
