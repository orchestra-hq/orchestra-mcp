import asyncio
import base64
import math
import statistics
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import UUID4, BaseModel, Field

from orchestramcp.errors import OrchestraAPIError

# Operations excluded from generation because they are served by the hand-written
# tools below: binary downloads that need base64 wrapping, and an endpoint whose
# upstream handler reads the raw request, so the spec declares no body for it.
HANDWRITTEN_OPERATION_IDS = (
    "download_task_run_log",
    "download_task_run_artifact",
    "validate_pipeline",
)

# 3MiB raw is ~4MiB base64, sent once as structuredContent, under the ~6MB Lambda limit.
MAX_DOWNLOAD_BYTES = 3 * 1024 * 1024

_RANGE_EXAMPLE = f"bytes=0-{MAX_DOWNLOAD_BYTES - 1}"

_DOWNLOAD_DESCRIPTION = (
    "Download a task run {kind} file, returned base64-encoded.{note} At most "
    f"{MAX_DOWNLOAD_BYTES // (1024 * 1024)}MiB of file content is returned per call; "
    f"fetch larger files in chunks by passing range_header (e.g. '{_RANGE_EXAMPLE}') "
    "and advancing the range each call."
)


class DownloadResult(BaseModel):
    filename: str
    content: str = Field(description="Base64-encoded file bytes.")
    encoding: Literal["base64"]
    size_bytes: int = Field(description="Decoded byte count.")
    content_range: str | None = Field(
        default=None, description="e.g. 'bytes 0-99/1000' for a ranged download; else null."
    )


_DOWNLOAD_OUTPUT_SCHEMA = DownloadResult.model_json_schema()


# Mirrors the header's description in the public spec, which the generated tools inherit.
AccountId = Annotated[
    UUID4 | None,
    Field(
        description=(
            "Act on this account rather than the one the credential resolves to. Omit it to "
            "use the credential's own account. An API key is issued to a single account, so it "
            "may only name that account; an OAuth token may name any account its grant covers."
        )
    ),
]


def _account_headers(account_id: UUID | None) -> dict[str, str]:
    return {"X-Orchestra-Account-Id": str(account_id)} if account_id else {}


# GET /task_runs and GET /pipeline_runs serve at most a 7-day window, so a requested
# triage window is clamped to it rather than rejected by the API.
MAX_WINDOW_HOURS = 7 * 24
DEFAULT_WINDOW_HOURS = 24

# The largest page each paginated endpoint accepts.
RUNS_PAGE_SIZE = 100
RUN_TASK_RUNS_PAGE_SIZE = 50

# Output caps. A digest is re-read by the agent on every triage turn, so it trades
# completeness for tokens and reports the totals it truncated against.
MAX_FAILING_RUNS = 20
MAX_FAILED_TASKS_PER_RUN = 10
MAX_SIBLING_TASK_RUNS = 100
MAX_RECENT_RUNS = 20
MAX_ARTIFACT_NAMES = 50
MAX_PARAMETER_CHARS = 2 * 1024
LOG_TAIL_BYTES = 8 * 1024

# profile_run caps. A large dbt run is thousands of operations; fetching is bounded
# so the call finishes inside the Lambda deadline and the response stays small.
OPERATIONS_PAGE_SIZE = 100
PAGE_FETCH_CONCURRENCY = 4
MAX_OPERATIONS_PER_TASK_RUN = 3000
MAX_OPERATION_PROFILES = 3
MAX_RUN_TASK_RUNS = 200
MAX_TASK_HISTORY = 1000
DEFAULT_PROFILE_TOP = 10
MAX_PROFILE_TOP = 50
MAX_CRITICAL_PATH_NODES = 30
MAX_PROBLEM_MESSAGE_CHARS = 500

# Task run statuses of a task not yet finished. A finished task can lack completedAt
# (cancelled or crashed), so being unfinished is read from the status, not from that.
IN_FLIGHT_STATUSES = {"CREATED", "QUEUED", "RUNNING", "PAUSED", "CANCELLING"}


def _lineage_url(ui_base_url: str, pipeline_run_id: str) -> str:
    return f"{ui_base_url}/pipeline-runs/{pipeline_run_id}/lineage"


def _window(hours: int) -> tuple[str, str, int]:
    """Resolve a window of the last ``hours``, clamped to what the API serves.

    The span asked for is a second short of the requested one, so a window clamped
    to the maximum cannot be rejected by a range check on the boundary itself.
    """
    hours = max(1, min(hours, MAX_WINDOW_HOURS))
    now = datetime.now(tz=UTC)
    time_from = now - timedelta(hours=hours) + timedelta(seconds=1)
    return time_from.isoformat(), now.isoformat(), hours


def _duration_seconds(started_at: str | None, completed_at: str | None) -> int | None:
    """Whole seconds between two API timestamps, or None if either cannot be read."""
    try:
        started = datetime.fromisoformat(started_at)
        completed = datetime.fromisoformat(completed_at)
        return round((completed - started).total_seconds())
    except (TypeError, ValueError):
        return None


def _bound_strings(value, limit: int = MAX_PARAMETER_CHARS):
    """Cut over-long strings anywhere inside a parameter object, keeping its shape.

    Task parameters carry arbitrary payloads — an inline script, a rendered SQL
    statement — and a digest cannot afford one verbatim. Structure survives so the
    agent still sees which parameters were set; only the oversized values are cut.
    A parameter object with a huge *number* of small keys is still passed whole, and
    the response-size guard in the request handler remains the backstop for that.
    """
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}… ({len(value)} chars)"
    if isinstance(value, dict):
        return {key: _bound_strings(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_bound_strings(item, limit) for item in value]
    return value


def _anomalies(record: dict) -> list[dict]:
    """Flatten the uuid-keyed anomaly map on a run or task run into a list."""
    return list((record.get("anomalies") or {}).values())


def _compact(record: dict) -> dict:
    """Drop empty values, which carry no signal and are re-read on every turn."""
    return {key: value for key, value in record.items() if value not in (None, "", [], {})}


def _task_digest(task_run: dict) -> dict:
    """Compact a task run down to what identifies a failure and explains it."""
    return _compact(
        {
            "taskRunId": task_run.get("id"),
            "task": task_run.get("taskName"),
            "taskId": task_run.get("taskId"),
            "integration": task_run.get("integration"),
            "integrationJob": task_run.get("integrationJob"),
            "status": task_run.get("status"),
            "message": task_run.get("message"),
            "externalStatus": task_run.get("externalStatus"),
            "externalMessage": task_run.get("externalMessage"),
            "platformLink": task_run.get("platformLink"),
            "attemptNumber": task_run.get("attemptNumber"),
            "anomalies": _anomalies(task_run),
        }
    )


def _utc(value: str | None) -> datetime | None:
    """Parse an API timestamp as aware UTC, reading one without an offset as UTC.

    Aware and naive datetimes cannot be compared, so every timestamp profile_run
    compares goes through here.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _span_seconds(rows: list[dict]) -> int | None:
    """Wall clock from the earliest start to the latest completion across rows."""
    starts = [t for r in rows if (t := _utc(r.get("startedAt")))]
    ends = [t for r in rows if (t := _utc(r.get("completedAt")))]
    if any(r.get("running") for r in rows):
        # A running row has no completedAt yet but has used time up to now.
        ends.append(datetime.now(tz=UTC))
    if not starts or not ends:
        return None
    return round((max(ends) - min(starts)).total_seconds())


def _critical_path(
    durations: dict[str, float], depends_on: dict[str, list[str]]
) -> tuple[list[str], dict[str, float], dict[str, int]]:
    """The longest duration-weighted chain through a DAG, each node's slack, and fan-out.

    Slack is how much a node could grow before it lengthens the run; zero on the
    critical path. Dependencies on nodes outside ``durations`` are ignored, so a
    truncated or partial node set still profiles. A cycle yields no path.
    """
    graph = {n: [d for d in depends_on.get(n, ()) if d in durations] for n in durations}
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError:
        return [], {}, {}
    finish: dict[str, float] = {}
    previous: dict[str, str | None] = {}
    for node in order:
        before = max(graph[node], key=finish.__getitem__, default=None)
        finish[node] = durations[node] + (finish[before] if before is not None else 0)
        previous[node] = before
    end = max(finish, key=finish.__getitem__, default=None)
    path = []
    while end is not None:
        path.append(end)
        end = previous[end]
    path.reverse()

    total = finish[path[-1]] if path else 0
    children: dict[str, list[str]] = defaultdict(list)
    for node, parents in graph.items():
        for parent in parents:
            children[parent].append(node)
    latest: dict[str, float] = {}
    for node in reversed(order):
        latest[node] = min((latest[c] - durations[c] for c in children[node]), default=total)
    slack = {node: round(latest[node] - finish[node], 1) for node in order}
    fan_out = {node: len(children[node]) for node in order}
    return path, slack, fan_out


def _profile(rows: list[dict], top: int) -> tuple[dict, list[str]]:
    """Where the time went across rows sharing one DAG: tasks of a run, or operations.

    Each row has ``id``, ``seconds`` and ``dependsOn`` plus display fields. Comparing
    criticalPathSeconds to wallClockSeconds separates a DAG-bound run (they match) from
    one waiting on threads or slots (wall clock well above the critical path). Also
    returns the full critical path, since the displayed one is capped.
    """
    durations = {row["id"]: row.get("seconds") or 0 for row in rows}
    path, slack, fan_out = _critical_path(
        durations, {row["id"]: row.get("dependsOn") or [] for row in rows}
    )
    path_seconds = round(sum(durations[n] for n in path), 1)
    if not path_seconds:
        # Untimed rows (e.g. dbt-project-evaluator checks) make a path of zeros.
        path = []
    on_path = set(path)
    wall_clock = _span_seconds(rows)
    summed = round(sum(durations.values()), 1)

    def display(row: dict) -> dict:
        shown = {k: v for k, v in row.items() if k not in ("dependsOn", "startedAt", "completedAt")}
        return _compact(
            {
                **shown,
                "onCriticalPath": row["id"] in on_path,
                "slackSeconds": slack.get(row["id"]),
                "downstreamCount": fan_out.get(row["id"]),
            }
        )

    by_id = {row["id"]: row for row in rows}
    timed = [row for row in rows if row.get("seconds")]
    slowest = sorted(timed, key=lambda row: row["seconds"], reverse=True)[:top]
    profile = _compact(
        {
            "wallClockSeconds": wall_clock,
            "summedSeconds": summed,
            "averageConcurrency": round(summed / wall_clock, 2) if wall_clock else None,
            "criticalPathSeconds": path_seconds if path else None,
            "criticalPathLength": len(path) or None,
            "criticalPath": [
                _compact({k: by_id[n].get(k) for k in ("id", "name", "seconds")})
                for n in path[:MAX_CRITICAL_PATH_NODES]
            ],
            "slowest": [display(row) for row in slowest],
        }
    )
    return profile, path


def _operation_row(operation: dict) -> dict:
    """Keep what profiling needs; drops externalDetail, which holds whole compiled SQL."""
    seconds = operation.get("operationDuration")
    if seconds is None:
        seconds = _duration_seconds(operation.get("startedAt"), operation.get("completedAt"))
    return _compact(
        {
            "id": operation.get("id"),
            "name": operation.get("operationName"),
            "externalId": operation.get("externalId"),
            "assetExternalId": operation.get("assetExternalId"),
            "type": operation.get("operationType"),
            "status": operation.get("operationStatus"),
            # Every succeeded operation says just "Succeeded"; keep only the informative ones.
            "message": (
                operation.get("message")
                if operation.get("operationStatus") != "SUCCEEDED"
                else None
            ),
            "seconds": round(seconds, 1) if seconds is not None else None,
            "rowsAffected": operation.get("rowsAffected"),
            "credits": operation.get("credits"),
            "creditsLabel": operation.get("creditsLabel"),
            "anomalies": _anomalies(operation),
            "dependsOn": operation.get("dependencies"),
            "startedAt": operation.get("startedAt"),
            "completedAt": operation.get("completedAt"),
        }
    )


def _pipeline_selector(pipeline_id_or_alias: str) -> dict:
    """Pick the selector the pipeline endpoints expect, by whether the value is a UUID."""
    try:
        UUID(pipeline_id_or_alias)
    except ValueError:
        return {"alias": pipeline_id_or_alias}
    return {"pipeline_id": pipeline_id_or_alias}


def _definition_integrations(definition: dict) -> list[str]:
    """Collect the integrations named by a pipeline definition's tasks.

    Entries under ``pipeline`` are either a task group, whose ``tasks`` hold the
    integrations, or a standalone task that names one itself.
    """
    integrations = set()
    for node in (definition.get("pipeline") or {}).values():
        if not isinstance(node, dict):
            continue
        tasks = node.get("tasks")
        for task in tasks.values() if isinstance(tasks, dict) else [node]:
            if isinstance(task, dict) and task.get("integration"):
                integrations.add(task["integration"])
    return sorted(integrations)


def register_handwritten(
    server: FastMCP,
    client: httpx.AsyncClient,
    ui_base_url: str,
) -> None:
    """Register the tools that cannot be generated from the spec.

    ``get_pipeline_run_lineage_url`` has no backing endpoint; the downloads return
    binary content that is base64-encoded so it survives as JSON; ``validate_pipeline``
    posts a body the spec does not declare. The composite triage tools each join
    several endpoints, so no single operation describes them.
    """
    _register_triage(server, client, ui_base_url)
    _register_workspace_git_connection(server, client, ui_base_url)

    @server.tool(
        annotations=ToolAnnotations(title="Get Pipeline Run Lineage URL", readOnlyHint=True)
    )
    def get_pipeline_run_lineage_url(pipeline_run_id: str) -> str:
        """Build the URL of a pipeline run's lineage graph in the Orchestra UI."""
        return _lineage_url(ui_base_url, pipeline_run_id)

    @server.tool(
        description=(
            "Validate a full pipeline definition document without creating or updating a "
            "pipeline. Use it to check a definition before create_pipeline or update_pipeline."
        ),
        annotations=ToolAnnotations(title="Validate Pipeline", readOnlyHint=True),
    )
    async def validate_pipeline(
        pipeline_definition: Annotated[
            dict[str, Any],
            Field(
                description=(
                    "Full pipeline definition document as JSON, matching the pipeline YAML "
                    'structure, e.g. {"version": "v1", "name": "...", "pipeline": '
                    "{...task groups...}}. Pass the whole document — version, name and "
                    "pipeline are required top-level keys; the task groups go under the "
                    "nested 'pipeline' key. Same document create_pipeline accepts."
                )
            ),
        ],
        canonicalize: Annotated[
            bool,
            Field(
                description=(
                    "When true, a valid response also includes the pipeline serialised in "
                    "Orchestra's canonical camelCase form under a 'pipeline' key."
                )
            ),
        ] = False,
        account_id: AccountId = None,
    ) -> dict:
        response = await client.post(
            "/public/pipelines/schema",
            json=pipeline_definition,
            params={"canonicalize": canonicalize},
            headers=_account_headers(account_id),
        )
        return response.json()

    async def _download(
        path: str, filename: str, range_header: str | None, account_id: UUID | None
    ) -> ToolResult:
        headers = _account_headers(account_id)
        if range_header:
            headers["Range"] = range_header
        async with client.stream(
            "GET", path, params={"filename": filename}, headers=headers
        ) as response:
            if response.status_code >= 400:
                await response.aread()
                hint = (
                    " The requested range is not satisfiable; check it against the file size."
                    if response.status_code == 416
                    else ""
                )
                raise ToolError(
                    f"Download of {filename} failed with HTTP {response.status_code}.{hint}"
                )
            chunks: list[bytes] = []
            received = 0
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                if received > MAX_DOWNLOAD_BYTES:
                    raise ToolError(
                        f"{filename} chunk exceeds the {MAX_DOWNLOAD_BYTES} bytes of file "
                        f"content that can be returned per call. Request the file in chunks "
                        f"with range_header, e.g. '{_RANGE_EXAMPLE}', then advance the range."
                    )
                chunks.append(chunk)
        content = b"".join(chunks)
        result = DownloadResult(
            filename=filename,
            content=base64.b64encode(content).decode("utf-8"),
            encoding="base64",
            size_bytes=len(content),
            content_range=response.headers.get("content-range"),
        )
        # Empty text content would make FastMCP copy the whole payload into it.
        return ToolResult(
            content=[
                TextContent(
                    type="text",
                    text=f"Downloaded {filename} ({len(content)} bytes) as structured content.",
                )
            ],
            structured_content=result.model_dump(),
        )

    @server.tool(
        description=_DOWNLOAD_DESCRIPTION.format(kind="log", note=""),
        output_schema=_DOWNLOAD_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Download Task Run Log", readOnlyHint=True),
    )
    async def download_task_run_log(
        pipeline_run_id: str,
        task_run_id: str,
        filename: str,
        range_header: str | None = None,
        account_id: AccountId = None,
    ) -> ToolResult:
        path = f"/public/pipeline_runs/{pipeline_run_id}/task_runs/{task_run_id}/logs/download"
        return await _download(path, filename, range_header, account_id=account_id)

    @server.tool(
        description=_DOWNLOAD_DESCRIPTION.format(
            kind="artifact", note=" Artifacts such as a dbt manifest.json are often tens of MB."
        ),
        output_schema=_DOWNLOAD_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Download Task Run Artifact", readOnlyHint=True),
    )
    async def download_task_run_artifact(
        pipeline_run_id: str,
        task_run_id: str,
        filename: str,
        range_header: str | None = None,
        account_id: AccountId = None,
    ) -> ToolResult:
        path = f"/public/pipeline_runs/{pipeline_run_id}/task_runs/{task_run_id}/artifacts/download"
        return await _download(path, filename, range_header, account_id=account_id)


def _register_triage(server: FastMCP, client: httpx.AsyncClient, ui_base_url: str) -> None:
    """Register the composite read tools, each answering one triage question in a call.

    They join several endpoints and page internally, so the agent spends no round
    trips on plumbing and never sees a cursor.
    """

    # Every helper below takes account_id with no default, so a call that forgets to
    # forward it fails outright instead of silently querying the default account.
    async def _get(path: str, account_id: UUID | None, params: dict | None = None) -> Any:
        response = await client.get(path, params=params, headers=_account_headers(account_id))
        return response.json()

    async def _paged(
        path: str, params: dict, page_size: int, limit: int, account_id: UUID | None
    ) -> tuple[list[dict], int]:
        """Follow pages until ``limit`` results are collected or the endpoint runs out.

        Returns the results alongside the endpoint's reported total, so a caller can
        say what it truncated against.
        """
        results: list[dict] = []
        total = 0
        page = 1
        while True:
            payload = await _get(path, account_id, {**params, "page": page, "page_size": page_size})
            batch = payload.get("results") or []
            total = payload.get("total") or len(results) + len(batch)
            results.extend(batch)
            if not batch or len(results) >= min(limit, total):
                break
            page += 1
        return results[:limit], total

    async def _resolve_environment(environment: str, account_id: UUID | None) -> dict:
        """Look up an environment by ID or name, so a caller can pass either."""
        environments = await _get("/public/environments", account_id=account_id)
        for candidate in environments:
            if environment == candidate.get("environmentId") or (
                environment.casefold() == (candidate.get("name") or "").casefold()
            ):
                return candidate
        available = ", ".join(sorted(c.get("name", "") for c in environments)) or "none"
        raise ToolError(f"No environment matches '{environment}'. Available: {available}.")

    async def _log_tail(base_path: str, account_id: UUID | None) -> dict | None:
        """Fetch the tail of the newest log on a task run, or None if it has no logs."""
        listing = await _get(f"{base_path}/logs", account_id=account_id)
        filenames = listing.get("filenames") or []
        if not filenames:
            return None
        files = listing.get("files") or {}
        newest = max(filenames, key=lambda name: (files.get(name) or {}).get("attemptNumber", 0))
        # Streamed into a bounded buffer rather than read whole: the suffix range
        # should make the body small, but a log ignoring it can run to hundreds of MB
        # and the Lambda has no memory to buffer one.
        try:
            received = 0
            tail = b""
            async with client.stream(
                "GET",
                f"{base_path}/logs/download",
                params={"filename": newest},
                headers={**_account_headers(account_id), "Range": f"bytes=-{LOG_TAIL_BYTES}"},
            ) as response:
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    tail = (tail + chunk)[-LOG_TAIL_BYTES:]
        except OrchestraAPIError as exc:
            return {"filename": newest, "unavailable": str(exc)}
        return {
            "filename": newest,
            "tail": tail.decode("utf-8", errors="replace"),
            # A honoured range returns exactly the cap for any longer log, so treat a
            # full buffer as truncated: over-reporting costs a download the agent did
            # not need, under-reporting has it believe a cut log is the whole one.
            "truncated": received >= LOG_TAIL_BYTES,
        }

    @server.tool(
        description=(
            "Start here for 'what is broken' or 'why did last night's run fail'. Returns every "
            "failing and warning pipeline run in the window, already joined to the task runs "
            "that failed inside it, with each task's message, externalMessage, platformLink and "
            "duration-vs-baseline anomalies. Retried attempts are excluded. Windows wider than "
            f"{MAX_WINDOW_HOURS} hours are clamped to that, the widest the API serves. Follow up "
            "on a single task run with diagnose."
        ),
        annotations=ToolAnnotations(title="What's Broken", readOnlyHint=True),
    )
    async def whats_broken(
        window_hours: int = DEFAULT_WINDOW_HOURS,
        environment: str | None = None,
        account_id: AccountId = None,
    ) -> dict:
        time_from, time_to, hours = _window(window_hours)
        environment_record = (
            await _resolve_environment(environment, account_id=account_id) if environment else None
        )

        run_params = {"status": "FAILED,WARNING", "time_from": time_from, "time_to": time_to}
        if environment_record:
            run_params["environments"] = environment_record["environmentId"]
        runs, run_total = await _paged(
            "/public/pipeline_runs",
            run_params,
            RUNS_PAGE_SIZE,
            MAX_FAILING_RUNS,
            account_id=account_id,
        )

        # One status-filtered sweep over the pipelines that failed, then group by run.
        # /task_runs cannot filter by pipeline run, but fetching per run would cost a
        # request per run and return every passing task alongside the failures.
        failed_tasks: list[dict] = []
        failed_task_total = 0
        pipeline_ids = sorted({run["pipelineId"] for run in runs})
        if pipeline_ids:
            failed_tasks, failed_task_total = await _paged(
                "/public/task_runs",
                {
                    "status": "FAILED,WARNING",
                    "time_from": time_from,
                    "time_to": time_to,
                    "pipeline_ids": ",".join(pipeline_ids),
                    "include_superseded": "false",
                },
                RUNS_PAGE_SIZE,
                MAX_FAILING_RUNS * MAX_FAILED_TASKS_PER_RUN,
                account_id=account_id,
            )
        tasks_by_run: dict[str, list[dict]] = {}
        for task_run in failed_tasks:
            tasks_by_run.setdefault(task_run.get("pipelineRunId"), []).append(task_run)

        failures = []
        dropped_tasks = False
        for run in runs:
            tasks = tasks_by_run.get(run["id"], [])
            dropped_tasks = dropped_tasks or len(tasks) > MAX_FAILED_TASKS_PER_RUN
            failure = _compact(
                {
                    "pipeline": run.get("pipelineName"),
                    "pipelineId": run.get("pipelineId"),
                    "pipelineRunId": run.get("id"),
                    "runStatus": run.get("runStatus"),
                    "environment": run.get("envName"),
                    "branch": run.get("branch"),
                    "startedAt": run.get("startedAt"),
                    "completedAt": run.get("completedAt"),
                    "message": run.get("message"),
                    "anomalies": _anomalies(run),
                    "lineageUrl": _lineage_url(ui_base_url, run["id"]),
                }
            )
            failure["failedTaskCount"] = len(tasks)
            failure["failedTasks"] = [
                _task_digest(task) for task in tasks[:MAX_FAILED_TASKS_PER_RUN]
            ]
            failures.append(failure)

        return {
            "window": {"from": time_from, "to": time_to, "hours": hours},
            "environment": environment_record["name"] if environment_record else None,
            "failingRunCount": run_total,
            "failures": failures,
            # Partial for any of three reasons: more failing runs than are listed,
            # a task sweep that hit its own cap (it is ordered by task run, not by
            # pipeline run, so a noisy window can starve a listed run), or a single
            # run with more failed tasks than the per-run cap shows.
            "truncated": (
                run_total > len(failures) or failed_task_total > len(failed_tasks) or dropped_tasks
            ),
        }

    @server.tool(
        description=(
            "Start here for 'why did this task run fail', before "
            "list_task_runs_for_pipeline_run, list_task_run_logs or download_task_run_log. "
            "Finds the task run by ID however old it is. Returns its status and messages, "
            "taskParameters and runParameters, the statuses of the upstream tasks it depends "
            "on, the tail of its newest log, and its artifact filenames. "
            "Over-long parameter values, the log tail and the artifact list are capped, and the "
            "response says which parts were cut. It does not return: the task run's operations "
            "(the failing dbt model, SQL statement or query; use list_operations with "
            "task_run_id), other or full logs (list_task_run_logs, download_task_run_log), "
            "artifact contents "
            "(download_task_run_artifact), or whether a retry of this task later passed "
            "(list_task_runs_for_pipeline_run)."
        ),
        annotations=ToolAnnotations(title="Diagnose Task Run", readOnlyHint=True),
    )
    async def diagnose(task_run_id: str, account_id: AccountId = None) -> dict:
        try:
            task_run = await _get(f"/public/task_runs/{task_run_id}", account_id=account_id)
        except OrchestraAPIError as exc:
            if exc.status_code == 404:
                raise ToolError(f"No task run found with ID {task_run_id}.") from exc
            raise
        pipeline_run_id = task_run["pipelineRunId"]

        siblings, sibling_total = await _paged(
            f"/public/pipeline_runs/{pipeline_run_id}/task_runs",
            {"include_superseded": "false"},
            RUN_TASK_RUNS_PAGE_SIZE,
            MAX_SIBLING_TASK_RUNS,
            account_id=account_id,
        )
        siblings_by_task_id = {sibling.get("taskId"): sibling for sibling in siblings}
        upstream = [
            _compact(
                {
                    "taskId": task_id,
                    "task": siblings_by_task_id.get(task_id, {}).get("taskName"),
                    "status": siblings_by_task_id.get(task_id, {}).get("status"),
                }
            )
            for task_id in task_run.get("dependsOn") or []
        ]

        base_path = f"/public/pipeline_runs/{pipeline_run_id}/task_runs/{task_run_id}"
        artifacts = await _get(f"{base_path}/artifacts", account_id=account_id)

        detail = _task_digest(task_run)
        detail.update(
            _compact(
                {
                    "pipelineRunId": pipeline_run_id,
                    "pipelineId": task_run.get("pipelineId"),
                    "startedAt": task_run.get("startedAt"),
                    "completedAt": task_run.get("completedAt"),
                    "durationSeconds": _duration_seconds(
                        task_run.get("startedAt"), task_run.get("completedAt")
                    ),
                }
            )
        )
        filenames = artifacts.get("filenames") or []
        return {
            "taskRun": detail,
            "taskParameters": _bound_strings(task_run.get("taskParameters") or {}),
            "runParameters": _bound_strings(task_run.get("runParameters") or {}),
            "upstream": upstream,
            # A run with more task runs than the cap can leave a dependency's status
            # unresolved, which would otherwise be indistinguishable from a dependency
            # that has no task run at all.
            "upstreamTruncated": sibling_total > len(siblings),
            "logTail": await _log_tail(base_path, account_id=account_id),
            "artifactCount": len(filenames),
            "artifacts": filenames[:MAX_ARTIFACT_NAMES],
            "lineageUrl": _lineage_url(ui_base_url, pipeline_run_id),
        }

    @server.tool(
        description=(
            "What an agent needs before editing or reasoning about a pipeline: its metadata, "
            "its full definition (the pipeline YAML structure as JSON), the integrations its "
            "tasks use, its recent run outcomes, and the median duration of its succeeded runs. "
            "Takes a pipeline ID or an alias. Run history covers the last 7 days, the widest "
            "window the API serves."
        ),
        annotations=ToolAnnotations(title="Pipeline Context", readOnlyHint=True),
    )
    async def pipeline_context(pipeline_id_or_alias: str, account_id: AccountId = None) -> dict:
        selector = _pipeline_selector(pipeline_id_or_alias)
        pipeline = await _get("/public/pipeline", account_id, selector)
        definition = await _get("/public/pipelines/data", account_id, selector)
        # Without an explicit window the API returns only the last 24 hours of runs.
        time_from, time_to, _ = _window(MAX_WINDOW_HOURS)
        runs, run_total = await _paged(
            "/public/pipeline_runs",
            {"pipeline_ids": pipeline["id"], "time_from": time_from, "time_to": time_to},
            RUNS_PAGE_SIZE,
            MAX_RECENT_RUNS,
            account_id=account_id,
        )

        recent_runs = []
        succeeded_durations = []
        for run in runs:
            duration = _duration_seconds(run.get("startedAt"), run.get("completedAt"))
            if duration is not None and run.get("runStatus") == "SUCCEEDED":
                succeeded_durations.append(duration)
            recent_runs.append(
                _compact(
                    {
                        "pipelineRunId": run.get("id"),
                        "runStatus": run.get("runStatus"),
                        "startedAt": run.get("startedAt"),
                        "durationSeconds": duration,
                        "message": run.get("message"),
                        "anomalies": _anomalies(run),
                    }
                )
            )

        return {
            "pipeline": _compact(
                {
                    "id": pipeline.get("id"),
                    "name": pipeline.get("name"),
                    "alias": pipeline.get("alias"),
                    "paused": pipeline.get("paused"),
                    "schedule": pipeline.get("schedule"),
                    "numTasks": pipeline.get("numTasks"),
                    "yamlPath": pipeline.get("yamlPath"),
                    "repository": pipeline.get("repository"),
                    "defaultBranch": pipeline.get("defaultBranch"),
                    "storageProvider": pipeline.get("storageProvider"),
                    "publishedVersionNumber": pipeline.get("publishedVersionNumber"),
                    "latestVersionNumber": pipeline.get("latestVersionNumber"),
                }
            ),
            "integrations": _definition_integrations(definition),
            "definition": definition,
            "recentRunCount": run_total,
            "recentRuns": recent_runs,
            "medianSucceededDurationSeconds": (
                round(statistics.median(succeeded_durations)) if succeeded_durations else None
            ),
        }

    async def _all_pages(
        path: str, params: dict, page_size: int, limit: int, account_id: UUID | None, keep=None
    ) -> tuple[list[dict], int]:
        """Like _paged, but fetches the pages after the first concurrently.

        ``keep`` trims each result as its page lands, so a caller never holds whole
        payloads for every page at once.
        """
        semaphore = asyncio.Semaphore(PAGE_FETCH_CONCURRENCY)

        async def page(number: int) -> tuple[list[dict], int]:
            async with semaphore:
                payload = await _get(
                    path, account_id, {**params, "page": number, "page_size": page_size}
                )
            results = payload.get("results") or []
            return [keep(r) for r in results] if keep else results, payload.get("total") or 0

        results, total = await page(1)
        pages = math.ceil(min(total, limit) / page_size)
        for batch, _ in await asyncio.gather(*(page(n) for n in range(2, pages + 1))):
            results.extend(batch)
        return results[:limit], total

    async def _operations(task_run: dict, account_id: UUID | None) -> tuple[list[dict], int, bool]:
        """A task run's operations, trimmed to profiling fields, and whether any are missing.

        /operations serves the last 24 hours unless given a window, even when filtered
        by task run, so the window is anchored on the task run's own start.
        """
        now = datetime.now(tz=UTC)
        started = _utc(task_run.get("startedAt") or task_run.get("createdAt"))
        time_from = (
            started - timedelta(hours=1) if started else now - timedelta(hours=MAX_WINDOW_HOURS - 1)
        )
        time_to = time_from + timedelta(hours=MAX_WINDOW_HOURS) - timedelta(seconds=1)
        ended = _utc(task_run.get("completedAt"))
        rows, total = await _all_pages(
            "/public/operations",
            {
                "task_run_id": task_run["id"],
                "time_from": time_from.isoformat(),
                "time_to": time_to.isoformat(),
            },
            OPERATIONS_PAGE_SIZE,
            MAX_OPERATIONS_PER_TASK_RUN,
            account_id,
            # Trimmed as each page lands, so whole compiled SQL is never held for a run.
            keep=_operation_row,
        )
        # Pages are offsets, so operations inserted mid-fetch (a running task run)
        # shift them and can repeat a row.
        rows = list({row["id"]: row for row in rows}.values())
        incomplete = (
            total > len(rows)
            # Still running: more operations are coming.
            or task_run.get("status") in IN_FLIGHT_STATUSES
            # The API serves at most a 7-day window, so a longer task run is cut short.
            or (ended is not None and ended > time_to)
        )
        return rows, total, incomplete

    @server.tool(
        description=(
            "Start here for 'why was this run slow', 'slowest dbt models', 'where is the "
            "bottleneck' or 'where does the time go'. Profiles one pipeline run: each task's "
            "duration against its median over the 7 days before the run, the critical path through the task DAG, and "
            "wall clock vs summed time (concurrency). Then, for the longest critical-path tasks "
            "(or task_run_id), the same over their operations (dbt models, tests, sources, "
            "syncs, refreshes): slowest operations with slack, downstream count, rows, credits "
            "and anomalies, the operation-level critical path, time by operation type, and "
            "failed or warning operations (tests, checks). A wall clock well above criticalPathSeconds means time "
            "lost waiting on threads or slots, not on slow nodes. Compiled SQL is not returned; "
            "use list_operations with task_run_id and external_id for one operation's SQL."
        ),
        annotations=ToolAnnotations(title="Profile Run", readOnlyHint=True),
    )
    async def profile_run(
        pipeline_run_id: str,
        task_run_id: str | None = None,
        top: int = DEFAULT_PROFILE_TOP,
        account_id: AccountId = None,
    ) -> dict:
        top = max(1, min(top, MAX_PROFILE_TOP))
        task_runs, task_run_total = await _paged(
            f"/public/pipeline_runs/{pipeline_run_id}/task_runs",
            {"include_superseded": "false"},
            RUN_TASK_RUNS_PAGE_SIZE,
            MAX_RUN_TASK_RUNS,
            account_id=account_id,
        )
        if not task_runs:
            raise ToolError(f"No task runs found for pipeline run {pipeline_run_id}.")

        now = datetime.now(tz=UTC)
        # "Normal" is the week before this run, not the week before now, so an older
        # run is not judged against later ones nor against itself.
        run_start = min((t for r in task_runs if (t := _utc(r.get("startedAt")))), default=now)
        history, _ = await _all_pages(
            "/public/task_runs",
            {
                "pipeline_ids": task_runs[0].get("pipelineId"),
                "status": "SUCCEEDED",
                "time_from": (
                    run_start - timedelta(hours=MAX_WINDOW_HOURS) + timedelta(seconds=1)
                ).isoformat(),
                "time_to": run_start.isoformat(),
                "include_superseded": "false",
            },
            RUNS_PAGE_SIZE,
            # ponytail: one cap across all tasks, so a big hourly pipeline gets medians
            # from its last few runs only; a per-task history endpoint would fix that.
            MAX_TASK_HISTORY,
            account_id,
        )
        past: dict[str, list[int]] = defaultdict(list)
        for past_run in history:
            if past_run.get("pipelineRunId") == pipeline_run_id:
                continue
            seconds = _duration_seconds(past_run.get("startedAt"), past_run.get("completedAt"))
            if seconds is not None:
                past[past_run.get("taskId")].append(seconds)

        # Keyed by task run, not task: several task runs in one run can share a taskId
        # (iterators), and dependsOn names tasks, so each edge fans out to all of them.
        run_ids_by_task: dict[str, list[str]] = defaultdict(list)
        for run in task_runs:
            run_ids_by_task[run.get("taskId")].append(run["id"])

        def running(run: dict) -> bool:
            return bool(run.get("startedAt")) and run.get("status") in IN_FLIGHT_STATUSES

        def task_seconds(run: dict) -> int | None:
            if run.get("completedAt"):
                return _duration_seconds(run.get("startedAt"), run.get("completedAt"))
            if not running(run):
                return None
            # Count it so far, or the slow task in flight scores zero.
            return round((now - _utc(run["startedAt"])).total_seconds())

        task_rows = [
            _compact(
                {
                    "id": run["id"],
                    "taskId": run.get("taskId"),
                    "name": run.get("taskName"),
                    "integration": run.get("integration"),
                    "status": run.get("status"),
                    "running": True if running(run) else None,
                    "seconds": task_seconds(run),
                    "medianSeconds": (
                        round(statistics.median(past[run.get("taskId")]))
                        if past[run.get("taskId")]
                        else None
                    ),
                    "anomalies": _anomalies(run),
                    "dependsOn": [
                        run_id
                        for task_id in run.get("dependsOn") or []
                        for run_id in run_ids_by_task.get(task_id, [])
                    ],
                    "startedAt": run.get("startedAt"),
                    "completedAt": run.get("completedAt"),
                }
            )
            for run in task_runs
        ]
        tasks, task_path = _profile(task_rows, top)

        if task_run_id:
            targets = [run for run in task_runs if run.get("id") == task_run_id]
            if not targets:
                try:
                    target = await _get(f"/public/task_runs/{task_run_id}", account_id=account_id)
                except OrchestraAPIError as exc:
                    if exc.status_code == 404:
                        raise ToolError(f"No task run found with ID {task_run_id}.") from exc
                    raise
                if target.get("pipelineRunId") != pipeline_run_id:
                    raise ToolError(
                        f"Task run {task_run_id} belongs to pipeline run "
                        f"{target.get('pipelineRunId')}, not {pipeline_run_id}."
                    )
                targets = [target]
        else:
            runs_by_id = {run["id"]: run for run in task_runs}
            seconds_by_id = {row["id"]: row.get("seconds") or 0 for row in task_rows}
            targets = [
                runs_by_id[run_id]
                for run_id in sorted(task_path, key=seconds_by_id.__getitem__, reverse=True)
            ][:MAX_OPERATION_PROFILES]

        operation_profiles = []
        for target in targets:
            rows, total, incomplete = await _operations(target, account_id)
            if not rows:
                continue
            by_type: dict[str, dict] = defaultdict(lambda: {"count": 0, "seconds": 0.0})
            for row in rows:
                by_type[row.get("type", "UNKNOWN")]["count"] += 1
                by_type[row.get("type", "UNKNOWN")]["seconds"] += row.get("seconds") or 0
            # Any type, not just tests: checks such as dbt-project-evaluator's report
            # their findings as warning operations of type UNKNOWN.
            problems = [
                _compact(
                    {
                        k: _bound_strings(row.get(k), MAX_PROBLEM_MESSAGE_CHARS)
                        for k in ("name", "externalId", "type", "status", "message")
                    }
                )
                for row in rows
                if row.get("status") in ("FAILED", "WARNING")
            ]
            operation_profiles.append(
                {
                    "taskRunId": target.get("id"),
                    "task": target.get("taskName"),
                    "integration": target.get("integration"),
                    "operationCount": total,
                    "truncated": incomplete,
                    "secondsByType": {
                        kind: {"count": agg["count"], "seconds": round(agg["seconds"], 1)}
                        for kind, agg in sorted(
                            by_type.items(), key=lambda item: item[1]["seconds"], reverse=True
                        )
                    },
                    **_profile(rows, top)[0],
                    "problemCount": len(problems),
                    "problems": problems[:top],
                }
            )

        return {
            "pipelineRunId": pipeline_run_id,
            "pipelineId": task_runs[0].get("pipelineId"),
            "lineageUrl": _lineage_url(ui_base_url, pipeline_run_id),
            "taskRunCount": task_run_total,
            "tasksTruncated": task_run_total > len(task_runs),
            "tasks": tasks,
            "operations": operation_profiles,
        }


def _register_workspace_git_connection(
    server: FastMCP, client: httpx.AsyncClient, ui_base_url: str
) -> None:
    @server.tool(
        description=(
            "The workspace-level Git connection: whether a Git provider (GitHub, GitLab, Azure "
            "DevOps, Bitbucket) is linked to the Orchestra account itself, which one, and the "
            "org or instance that identifies it. This is the account link used for Git-backed "
            "pipelines, not the Git credentials an integration task uses (e.g. a Python or dbt "
            "task's repository connection); see list_integration_connections for those. Call it "
            "during onboarding, and again after the user links Git to confirm it."
        ),
        annotations=ToolAnnotations(title="Get Workspace Git Connection", readOnlyHint=True),
    )
    async def get_workspace_git_connection(account_id: AccountId = None) -> dict:
        # Git lives on another API under the same host; the client's auth is host-agnostic.
        git = (
            await client.get(
                f"{ui_base_url}/api/gitbridge/public/connection",
                headers=_account_headers(account_id),
            )
        ).json()
        # connected stays even when False; empty provider details are dropped.
        return {
            "connected": bool(git.get("connected")),
            **_compact(
                {
                    "provider": git.get("git_source"),
                    "githubOrg": git.get("github_org"),
                    "githubEnterpriseUrl": git.get("github_enterprise_url"),
                    "gitlabUrl": git.get("self_hosted_instance_url"),
                    "azureOrganization": git.get("organization_name"),
                    "bitbucketWorkspace": git.get("workspace"),
                }
            ),
        }
