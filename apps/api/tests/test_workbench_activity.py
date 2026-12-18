from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from nexus.api import main
from nexus.core import events
from nexus.core.activity import job_activity_task_id, tool_preview
from nexus.core.events import EventStore, EventType
from nexus.core.jobs import DurableJob, JobStatus
from nexus.core.task import Task
from nexus.core.tool_execution import ToolExecutor
from nexus.core.tools import tool_registry


def test_job_activity_reports_actual_tool_invocation_and_completion(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(str(tmp_path / "activity.sqlite3"))
    monkeypatch.setattr(events, "event_store", store)
    monkeypatch.setattr(main, "event_store", store)
    job = DurableJob(job_id=uuid4(), objective="Calculate 14 * 3", owner_id="demo-owner", status=JobStatus.RUNNING)
    monkeypatch.setattr(main.job_manager, "get", lambda job_id: job)
    task = Task(task_id=job_activity_task_id(job.job_id, 0), objective=job.objective)

    result = ToolExecutor().execute(task, "calculator", {"expression": "14*3"})
    assert result.success
    assert result.output["result"] == "42"
    client = TestClient(main.app)
    path = f"/api/v1/jobs/{job.job_id}/activity"
    assert client.get(path, headers={"X-User-Id": "another-user"}).status_code == 404
    response = client.get(path, headers={"X-User-Id": "demo-owner"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "running"
    started, finished = payload["events"]
    assert started["event_type"] == EventType.TOOL_STARTED.value
    assert started["data"]["call"] == "calculator(expression='14*3')"
    assert "def calculator(" in started["data"]["source"]
    assert finished["event_type"] == EventType.TOOL_FINISHED.value
    assert started["data"]["call_id"] == finished["data"]["call_id"]
    assert finished["data"]["success"] is True
    assert finished["data"]["duration_ms"] >= 0
    assert "output" not in finished["data"]


def test_public_trace_omits_document_and_dataset_values() -> None:
    preview = tool_preview(tool_registry.get("analyze_dataset"), {
        "csv_text": "private-cell-value", "target": "private-column",
    })
    assert preview["call"] == "analyze_dataset(csv_text=..., target=...)"
    assert "private-cell-value" not in str(preview)
    assert "private-column" not in str(preview)
    assert preview["inputs_omitted"] is True


def test_rejected_tool_does_not_claim_execution(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(str(tmp_path / "activity.sqlite3"))
    monkeypatch.setattr(events, "event_store", store)
    task = Task(objective="invalid tool parameters")
    result = ToolExecutor().execute(task, "calculator", {"unexpected": "invalid"})
    assert not result.success
    assert store.task_timeline(task.task_id) == []
