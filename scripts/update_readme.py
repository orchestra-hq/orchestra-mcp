"""Regenerate the Available Tools table in README.md from the Orchestra OpenAPI specs.

Run daily by .github/workflows/update_readme.yml, or locally with:

    uv run python scripts/update_readme.py
"""

import os
import re
from pathlib import Path

from orchestramcp.adaptations import ADAPTATIONS, DELETE_NEEDS_OAUTH
from orchestramcp.spec import load_spec, mcp_operations, tool_name

DEFAULT_SPEC_URL = "https://app.getorchestra.io/api/engine/openapi.json"
DEFAULT_PLATFORM_SPEC_URL = "https://app.getorchestra.io/public/v1/openapi.json"
DEFAULT_AGENTS_SPEC_URL = "https://app.getorchestra.io/api/ai/v1/openapi.json"
README = Path(__file__).resolve().parent.parent / "README.md"

START_MARKER = "<!-- available-tools:start -->"
END_MARKER = "<!-- available-tools:end -->"

TABLE_HEADER = (
    "| Tool | Auth required | Purpose | Category |\n|------|---------------|---------|------|"
)

# Tools callable without an Orchestra API key.
NO_AUTH_TOOLS = {"validate_pipeline", "get_pipeline_run_lineage_url"}

# Display order for categories (spec tags). Unlisted tags sort last; within a
# category, rows keep their spec order.
CATEGORY_ORDER = (
    "Triage",
    "Pipelines",
    "Pipeline Runs",
    "Task Runs",
    "Incidents",
    "Incident settings",
    "Monitors",
    "Operations",
    "Assets",
    "Logs",
    "Artifacts",
    "Integrations",
    "Integration Connections",
    "Environments",
    "State",
    "Audit",
    "Accounts",
    "Agents",
    "Agent Sessions",
    "Skills",
    "Outposts",
)

# Hand-written tools with no single backing endpoint (see orchestramcp/handwritten.py),
# so their rows cannot be derived from the spec.
HANDWRITTEN_ROWS = (
    (
        "whats_broken",
        "Failing and warning pipeline runs in a window, pre-joined to the task runs that failed inside them, with messages, platform links and duration anomalies.",
        "Triage",
    ),
    (
        "diagnose",
        "Deep dive on one task run: parameters, upstream task statuses, log tail and artifact filenames.",
        "Triage",
    ),
    (
        "pipeline_context",
        "A pipeline's metadata, full definition, integrations, recent run outcomes and median succeeded duration.",
        "Triage",
    ),
    (
        "get_workspace_git_connection",
        "The workspace-level Git connection (not integration-task Git credentials): whether a provider is linked, which one, and the org or instance that identifies it.",
        "Accounts",
    ),
    (
        "get_pipeline_run_lineage_url",
        "Build the URL of a pipeline run's lineage graph in the Orchestra UI (derived from `ORCHESTRA_ENV`).",
        "Pipeline Runs",
    ),
    (
        "list_outposts",
        "The outposts the caller may use, with each one's alias and whether a worker is online (`GET /api/relay/requester/v1/outposts`).",
        "Outposts",
    ),
    (
        "run_outpost_action",
        "Run one action, such as `std.command.run`, on an outpost and return its result, or a queued/running status with no result if it outlasts the 25s relay wait (then use `get_outpost_action`); relay_srv decides whether the caller may (`POST /api/relay/requester/v1/outposts/{alias}/actions`).",
        "Outposts",
    ),
    (
        "get_outpost",
        "One outpost: how many workers are online and the action types it can run, attached MCP servers' tools included (`GET /api/relay/requester/v1/outposts/{alias}`).",
        "Outposts",
    ),
    (
        "get_outpost_action_type",
        "One action type an outpost offers, with the input schema `run_outpost_action` must match (from `GET /api/relay/requester/v1/outposts/{alias}`).",
        "Outposts",
    ),
    (
        "get_outpost_action",
        "An action run on an outpost, with its result once finished (`GET /api/relay/requester/v1/outposts/{alias}/actions/{id}`).",
        "Outposts",
    ),
)


def _purpose(operation: dict, method: str, path: str) -> str:
    """Describe a tool the way the MCP server presents it, with its endpoint."""
    adaptation = ADAPTATIONS.get(operation.get("operationId"))
    text = (
        adaptation.description
        if adaptation and adaptation.description
        else operation.get("summary", "")
    )
    text = " ".join(text.split()).rstrip(".")
    endpoint = f"`{method.upper()} {path.removeprefix('/public')}`"
    if method == "delete":
        return f"{text} ({endpoint}). {DELETE_NEEDS_OAUTH}"
    return f"{text} ({endpoint})."


def render_table(*specs: dict) -> str:
    rows = [
        (
            tool_name(operation["operationId"]),
            _purpose(operation, method, path),
            (operation.get("tags") or ["Other"])[0],
        )
        for spec in specs
        for path, method, operation in mcp_operations(spec)
    ]
    rows.extend(HANDWRITTEN_ROWS)

    def category_rank(row: tuple[str, str, str]) -> int:
        category = row[2]
        return CATEGORY_ORDER.index(category) if category in CATEGORY_ORDER else len(CATEGORY_ORDER)

    rows.sort(key=category_rank)
    lines = [TABLE_HEADER]
    for tool, purpose, category in rows:
        auth = "No" if tool in NO_AUTH_TOOLS else "Yes"
        lines.append(f"| `{tool}` | {auth} | {purpose} | {category} |")
    return "\n".join(lines)


def replace_table(readme: str, table: str) -> str:
    pattern = re.compile(re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER), re.DOTALL)
    if not pattern.search(readme):
        raise ValueError(f"README is missing the {START_MARKER} / {END_MARKER} markers")
    return pattern.sub(lambda _: f"{START_MARKER}\n{table}\n{END_MARKER}", readme)


def main() -> None:
    spec = load_spec(os.getenv("ORCHESTRA_OPENAPI_URL") or DEFAULT_SPEC_URL)
    platform_spec = load_spec(
        os.getenv("ORCHESTRA_PLATFORM_OPENAPI_URL") or DEFAULT_PLATFORM_SPEC_URL
    )
    agents_spec = load_spec(os.getenv("ORCHESTRA_AGENTS_OPENAPI_URL") or DEFAULT_AGENTS_SPEC_URL)
    readme = README.read_text(encoding="utf-8")
    table = render_table(spec, platform_spec, agents_spec)
    README.write_text(replace_table(readme, table), encoding="utf-8")


if __name__ == "__main__":
    main()
