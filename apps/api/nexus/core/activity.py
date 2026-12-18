"""Bounded execution evidence for the local workbench (not model reasoning)."""
from __future__ import annotations

import inspect
import re
from textwrap import dedent
from typing import Any
from uuid import UUID, uuid5

# Only public, shipped NEXUS analysis/tool implementations may expose source.
_SOURCE_MODULES = {
    "nexus.core.tools", "nexus.core.ml_tools", "nexus.core.knowledge",
    "nexus.core.research", "nexus.core.data_engine", "nexus.core.data_pipeline",
    "nexus.core.ml_engine",
}
_MAX_SOURCE = 6000


def job_activity_task_id(job_id: UUID, attempt: int) -> UUID:
    """Stable correlation before a durable job starts, independent of run creation."""
    return uuid5(job_id, f"nexus-activity-attempt:{attempt}")


def public_source(function: Any) -> str | None:
    if getattr(function, "__module__", None) not in _SOURCE_MODULES:
        return None
    try:
        source = dedent(inspect.getsource(function))
    except (OSError, TypeError):
        return None
    if len(source) > _MAX_SOURCE:
        return source[:_MAX_SOURCE] + "\n# Source preview truncated."
    return source


def _safe_argument(name: str, value: Any) -> str:
    # Never include document text, prompts, CSV payloads, arbitrary commands,
    # credentials, or tool output. Only safe, bounded scalar inputs are shown.
    if name == "expression" and isinstance(value, str):
        if len(value) <= 160 and re.fullmatch(r"[0-9+*/().% \-]+", value):
            return repr(value)
    if name in {"top_k", "max_queries", "results_per_query"} and type(value) is int:
        return repr(value)
    if name == "dataset_id" and isinstance(value, str):
        try:
            return repr(str(UUID(value)))
        except ValueError:
            pass
    if name == "target" and value is None:
        return "None"
    return "..."


def tool_preview(tool: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # Use the validated registry name and only its declared argument names.
    names = tool.input_schema.get("properties", {})
    pieces = [f"{name}={_safe_argument(name, arguments[name])}" for name in names if name in arguments]
    return {
        "call": f"{tool.name}({', '.join(pieces)})",
        "source": public_source(tool.handler),
        "inputs_omitted": any(piece.endswith("=...") for piece in pieces),
    }


def operation_preview(function: Any, invocation: str) -> dict[str, Any]:
    """Describe an actual, fixed server-side data-service invocation."""
    return {"call": invocation, "source": public_source(function)}


def public_activity(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the job view scoped and avoid returning arbitrary event payload fields."""
    fields = {"model_id", "provider", "step_id", "step_count", "tool_name",
              "call_id", "call", "source", "inputs_omitted", "success",
              "duration_ms", "attempt", "next_attempt", "passed"}
    return [
        {
            "event_id": row["event_id"],
            "event_type": row["event_type"],
            "timestamp": row["timestamp"],
            "message": str(row["message"])[:300],
            "data": {key: value for key, value in row["data"].items() if key in fields},
        }
        for row in records[-120:]
    ]
