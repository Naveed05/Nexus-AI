from pathlib import Path
from uuid import UUID, uuid4
import json
import time
import os

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.testclient import TestClient
from fastapi.staticfiles import StaticFiles

from nexus.core.config import settings
from nexus.core.dataset_workspace import DatasetWorkspace
from nexus.core.documents import DocumentParseError, DocumentWorkspace
from nexus.core.engine import engine
from nexus.core.files import FileNotFoundError as NexusFileNotFoundError
from nexus.core.files import FileRegistry, LocalFileStore
from nexus.core.knowledge import KnowledgeEngine, configure_knowledge_engine
from nexus.core.memory import MemoryKind, memory_store
from nexus.core.models import BYOKProviderError, ProviderCredentialError, ProviderNotConfiguredError, ModelSpec, SUPPORTED_PROVIDERS, provider_model_specs, byok_provider_manager, model_health_registry, model_registry
from nexus.core.research import ResearchEngine
from nexus.core.runtime import AgentRuntime, RunBudget
from nexus.core.production_runtime import ProductionRuntime
from nexus.core.product import product_catalog
from nexus.core.http_telemetry import observe_http_request
from nexus.core.observability import observability
from nexus.core.metrics import service_metrics
from nexus.core.rate_limit import RateLimitExceeded, SlidingWindowRateLimiter
from nexus.core.scale import build_scale_topology, topology_payload
from nexus.core.production_scale import build_scale_deployment, deployment_payload
from nexus.core.workflow_templates import get_workflow_template, list_workflow_templates
from nexus.core.multi_agent import DelegationRequest, default_agent_registry
from nexus.core.supervisor import AgentSupervisor
from nexus.core.collaboration_audit import CollaborationAuditLog
from nexus.core.control_center import build_control_center_summary
from nexus.core.artifacts import ArtifactNotFoundError, ArtifactRegistry, LocalArtifactStore
from nexus.core.jobs import DurableJobManager, JobStore, job_payload
from nexus.core.workflows import Workflow, WorkflowStep, WorkflowStepStatus, WorkflowStore, WorkflowValidationError, WorkflowControlError, WorkflowControlPlane, validate_workflow, workflow_payload, workflow_metrics, workflow_health, WORKFLOW_TEMPLATES, WorkflowScheduler, evaluate_condition, ready_steps
from nexus.core.distributed_workers import WorkerCoordinator, worker_payload
from nexus.core.agent_workflows import AgentWorkflowStore, AgentWorkflowOrchestrator, AgentWorkItem, AgentWorkflowValidationError, AgentWorkflowOrchestrationError, agent_workflow_payload
from nexus.core.evaluation_intelligence import EvaluationIntelligenceStore, compare_reports, trend_summary, telemetry_event
from nexus.core.evaluation_control import EvaluationControlPlane, EvaluationPolicy
from nexus.core.reliability import ReliabilityStore, ReliabilityControlPlane
from nexus.core.governance import GovernanceStore, GovernanceError, governance_payload
from nexus.core.production_release import build_release_manifest, readiness_payload as production_readiness_payload, release_payload
from nexus.core.resilience import BackupError, backup_payload, create_backup, list_backups, verify_backup
from nexus.core.events import event_store
from nexus.core.activity import job_activity_task_id, public_activity
from nexus.core.schemas import ExecutionResponse, ResearchRequest, ResearchResponse, TaskCreate, TaskResponse, WorkflowCreate, AgentWorkflowCreate
from nexus.core.task import Task
from nexus.core.tool_execution import tool_executor
from nexus.core.tools import configure_dataset_workspace, tool_registry
from nexus.core.workspaces import WorkspaceNotFoundError, workspace_registry
from nexus.core.collaboration_runtime import CollaborationRuntime
from nexus.core.distributed_execution import DistributedExecutionBridge
from nexus.core.governance_guard import GovernanceGuard
from nexus.core.phase_59_61 import PhaseControlPlane
from nexus.core.workspace_intelligence import WorkspaceIntelligence
from nexus.core.rag_intelligence import RAGIntelligence
from nexus.core.data_science_intelligence import DataScienceIntelligence
from nexus.core.platform2 import ResourceGraphStore, ResourceLink, ExecutionTrace, IdentityStore, infrastructure_plan, AdaptivePlanner, SpecialistRegistry, Specialist, ConnectorRegistry, Connector, AnalyticsEngine, CostLedger, SecurityPolicyEngine, MultimodalRegistry, DeveloperWorkflow, PlatformReleaseChecker

app = FastAPI(title=settings.app_name, version=settings.service_version)
artifact_store = LocalArtifactStore(settings.artifact_storage_path)
artifact_registry = ArtifactRegistry(settings.artifact_registry_path)
app.middleware("http")(observe_http_request)

@app.middleware("http")
async def beta_guard(request: Request, call_next):
    if request.method != "OPTIONS":
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > settings.max_request_body_bytes:
            return Response("request body too large", status_code=413)
        client_id = request.headers.get("X-Nexus-User-ID") or (request.client.host if request.client else "unknown")
        try:
            rate_limiter.check(client_id)
        except RateLimitExceeded:
            return Response("rate limit exceeded", status_code=429, headers={"Retry-After": "60"})
        if settings.environment.lower() == "production" and settings.beta_access_key:
            if request.headers.get("X-Nexus-Beta-Key") != settings.beta_access_key:
                return Response("beta access key required", status_code=401)
        if settings.governance_enforced and request.url.path.startswith("/api/v1/"):
            public = {"/api/v1/ready", "/api/v1/health"}
            if request.url.path not in public and not request.url.path.startswith("/api/v1/production/release"):
                guard = globals().get("governance_guard")
                if guard is not None:
                    bootstrap = request.url.path == "/api/v1/governance/principals" and request.method == "POST" and governance_store.principal_count() == 0
                    if bootstrap:
                        return await call_next(request)
                    permission = "read" if request.method in {"GET", "HEAD", "OPTIONS"} else "execute"
                    if request.url.path.startswith("/api/v1/governance/"):
                        permission = "read" if request.method in {"GET", "HEAD", "OPTIONS"} else "govern"
                    try:
                        decision = guard.require(request, permission)
                        request.state.nexus_principal = decision.principal
                    except HTTPException as exc:
                        return Response(str(exc.detail), status_code=exc.status_code)
    return await call_next(request)

@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
    )
    return response
@app.get("/api/v1/platform/resource-graph/{workspace_id}")
def platform_resource_graph(workspace_id: UUID, resource_type: str | None = None) -> dict:
    _require_workspace(workspace_id)
    links = resource_graph.list(str(workspace_id), resource_type)
    return {"workspace_id": str(workspace_id), "summary": resource_graph.summary(str(workspace_id)), "resources": [vars(x) for x in links]}

@app.post("/api/v1/platform/resource-graph")
def platform_resource_link(payload: dict) -> dict:
    for key in ("resource_id", "workspace_id", "resource_type"):
        if not str(payload.get(key, "")).strip(): raise HTTPException(status_code=422, detail=key + " is required")
    _require_workspace(UUID(payload["workspace_id"]))
    link = ResourceLink(str(payload["resource_id"]), str(payload["workspace_id"]), str(payload["resource_type"]), payload.get("owner_id"), payload.get("parent_id"), metadata=payload.get("metadata", {}))
    return vars(resource_graph.upsert(link))

@app.get("/api/v1/platform/execution-trace")
def platform_execution_trace(task_id: UUID | None = None, limit: int = 500) -> dict:
    return execution_trace.timeline(task_id, max(1, min(limit, 5000)))

@app.get("/api/v1/platform/identity/tenant/{tenant_id}")
def platform_identity_tenant(tenant_id: str) -> list[dict]:
    return [vars(p) for p in identity_store.list_tenant(tenant_id)]

@app.post("/api/v1/platform/identity/principals")
def platform_identity_create(payload: dict) -> dict:
    if not payload.get("tenant_id") or not payload.get("name"): raise HTTPException(status_code=422, detail="tenant_id and name are required")
    return vars(identity_store.create(str(payload["tenant_id"]), str(payload["name"]), tuple(payload.get("roles", ["member"]))))

@app.get("/api/v1/platform/infrastructure")
def platform_infrastructure() -> dict: return infrastructure_plan(settings).as_dict()

@app.post("/api/v1/platform/agents/plan")
def platform_agent_plan(payload: dict) -> dict: return vars(adaptive_planner.plan(str(payload.get("objective", "")), payload.get("capabilities", []), str(payload.get("risk_level", "low"))))

@app.get("/api/v1/platform/specialists")
def platform_specialists() -> list[dict]: return [vars(x) for x in specialist_registry.list()]

@app.get("/api/v1/platform/connectors")
def platform_connectors() -> list[dict]: return [vars(x) for x in connector_registry.list()]

@app.get("/api/v1/platform/analytics")
def platform_analytics() -> dict: return analytics_engine.execution()

@app.get("/api/v1/platform/cost/{tenant_id}")
def platform_cost(tenant_id: str) -> dict: return cost_ledger.usage(tenant_id)

@app.post("/api/v1/platform/cost/{tenant_id}")
def platform_cost_record(tenant_id: str, payload: dict) -> dict:
    return {"entry_id": cost_ledger.record(tenant_id, float(payload.get("units", 0)), float(payload.get("cost", 0)), str(payload.get("category", "other")), payload.get("run_id"))}

@app.post("/api/v1/platform/security/check")
def platform_security_check(payload: dict) -> dict: return security_policy.check(str(payload.get("action", "unknown")), risk_level=str(payload.get("risk_level", "low")), roles=payload.get("roles", []))

@app.post("/api/v1/platform/multimodal/assets")
def platform_multimodal_asset(payload: dict) -> dict:
    import base64
    try: data = base64.b64decode(str(payload.get("data", "")), validate=True)
    except Exception as exc: raise HTTPException(status_code=422, detail="data must be base64") from exc
    return vars(multimodal_registry.register(data, str(payload.get("modality", "unknown")), payload.get("workspace_id"), payload.get("mime_type")))

@app.post("/api/v1/platform/developer/plan")
def platform_developer_plan(payload: dict) -> dict: return developer_workflow.inspect(str(payload.get("objective", "")), payload.get("files", []))

@app.get("/api/v1/platform/release/readiness")
def platform_release_readiness() -> dict: return platform_release_checker.check(settings)

@app.get("/api/v1/workspaces/{workspace_id}/intelligence/summary")
def workspace_intelligence_summary(workspace_id: UUID) -> dict:
    _require_workspace(workspace_id)
    return workspace_intelligence.summary(workspace_id)


@app.get("/api/v1/workspaces/{workspace_id}/intelligence/inventory")
def workspace_intelligence_inventory(workspace_id: UUID) -> dict:
    _require_workspace(workspace_id)
    return workspace_intelligence.inventory(workspace_id)


@app.get("/api/v1/workspaces/{workspace_id}/intelligence/context")
def workspace_intelligence_context(workspace_id: UUID, objective: str | None = None, max_chars: int = 8000) -> dict:
    _require_workspace(workspace_id)
    try:
        return workspace_intelligence.context_pack(workspace_id, objective=objective, max_chars=max_chars)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/workspaces/{workspace_id}/intelligence/readiness")
def workspace_intelligence_readiness(workspace_id: UUID) -> dict:
    _require_workspace(workspace_id)
    return workspace_intelligence.readiness(workspace_id)


@app.post("/api/v1/knowledge/evidence")
def knowledge_evidence(payload: dict, x_user_id: str = Header(default="local-user")) -> dict:
    workspace_id = UUID(payload["workspace_id"]) if payload.get("workspace_id") else None
    if workspace_id is not None:
        _require_workspace(workspace_id)
    try:
        return rag_intelligence.retrieve(str(payload.get("query", "")), workspace_id=workspace_id, top_k=int(payload.get("top_k", 5)), document_id=UUID(payload["document_id"]) if payload.get("document_id") else None).as_dict()
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/v1/knowledge/context")
def knowledge_answer_context(payload: dict) -> dict:
    workspace_id = UUID(payload["workspace_id"]) if payload.get("workspace_id") else None
    if workspace_id is not None:
        _require_workspace(workspace_id)
    try:
        return rag_intelligence.answer_context(str(payload.get("query", "")), workspace_id=workspace_id, top_k=int(payload.get("top_k", 5)))
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/datasets/{dataset_id}/intelligence/profile")
def dataset_intelligence_profile(dataset_id: UUID) -> dict:
    try:
        return data_science_intelligence.profile(dataset_id)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/datasets/{dataset_id}/intelligence/analyze")
def dataset_intelligence_analyze(dataset_id: UUID, payload: dict | None = None) -> dict:
    try:
        return data_science_intelligence.analyze(dataset_id, (payload or {}).get("target"))
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/v1/datasets/{dataset_id}/intelligence/baseline")
def dataset_intelligence_baseline(dataset_id: UUID, payload: dict) -> dict:
    try:
        target = str(payload.get("target", "")).strip()
        if not target:
            raise ValueError("target is required")
        return data_science_intelligence.baseline(dataset_id, target)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/datasets/{dataset_id}/intelligence/history")
def dataset_intelligence_history(dataset_id: UUID, limit: int = 50) -> list[dict]:
    try:
        return data_science_intelligence.history(dataset_id, limit)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/product/templates")
def product_templates() -> list[dict]:
    return [
        {"template_id": item.template_id, "name": item.name, "description": item.description,
         "objective": item.objective, "capabilities": list(item.capabilities), "risk_level": item.risk_level}
        for item in list_workflow_templates()
    ]


@app.get("/api/v1/product/templates/{template_id}")
def product_template(template_id: str) -> dict:
    try:
        item = get_workflow_template(template_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="unknown workflow template") from exc
    return {"template_id": item.template_id, "name": item.name, "description": item.description,
            "objective": item.objective, "capabilities": list(item.capabilities), "risk_level": item.risk_level}


@app.get("/api/v1/product/onboarding")
def product_onboarding(x_user_id: str = Header(default="local-user")) -> dict:
    user_id = x_user_id.strip() or "local-user"
    profile = product_catalog.profile(user_id)
    return {"steps": [{"id": "workspace", "label": "Create or select a workspace", "complete": bool(workspace_registry.list())}, {"id": "template", "label": "Start from a workflow template", "complete": True}, {"id": "execution", "label": "Run and verify a task", "complete": False}, {"id": "memory", "label": "Save useful workspace context", "complete": False}], "plan_id": profile.plan_id}


@app.get("/api/v1/product/plans")
def product_plans() -> list[dict]:
    return [
        {"plan_id": plan.plan_id, "name": plan.name, "description": plan.description,
         "monthly_run_limit": plan.monthly_run_limit, "monthly_file_limit": plan.monthly_file_limit,
         "max_file_bytes": plan.max_file_bytes, "features": list(plan.features)}
        for plan in product_catalog.plans()
    ]


@app.get("/api/v1/product/profile")
def product_profile(x_user_id: str = Header(default="local-user")) -> dict:
    profile = product_catalog.profile(x_user_id.strip() or "local-user")
    return {"user_id": profile.user_id, "plan_id": profile.plan_id, "created_at": profile.created_at.isoformat()}


@app.get("/api/v1/product/usage")
def product_usage(x_user_id: str = Header(default="local-user")) -> dict:
    usage = product_catalog.usage(x_user_id.strip() or "local-user")
    return {"user_id": usage.user_id, "plan_id": usage.plan_id, "runs_used": usage.runs_used,
            "runs_limit": usage.runs_limit, "files_used": usage.files_used,
            "files_limit": usage.files_limit, "reset_at": usage.reset_at.isoformat()}


WEB_ROOT = Path(__file__).resolve().parents[3] / "web"
app.mount("/web", StaticFiles(directory=WEB_ROOT), name="web")

@app.get("/")
def frontend() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html")
client = TestClient(app)
dataset_workspace = DatasetWorkspace(settings.dataset_storage_path)
configure_dataset_workspace(dataset_workspace)
file_store = LocalFileStore(settings.file_storage_path)
file_registry = FileRegistry(settings.file_storage_path + ".sqlite3")
document_workspace = DocumentWorkspace(Path(settings.file_storage_path) / "documents")
knowledge_engine = KnowledgeEngine(document_workspace, settings.knowledge_index_path)
configure_knowledge_engine(knowledge_engine)
workspace_intelligence = WorkspaceIntelligence(workspace_registry, memory_store)
rag_intelligence = RAGIntelligence(knowledge_engine)
data_science_intelligence = DataScienceIntelligence(dataset_workspace, settings.job_storage_path.replace("jobs.sqlite3", "data_science.sqlite3"))
research_engine = ResearchEngine()
agent_runtime = AgentRuntime(settings.run_storage_path,)
production_runtime = ProductionRuntime(store_path=settings.run_storage_path, engine=engine)
rate_limiter = SlidingWindowRateLimiter(limit=settings.rate_limit_per_minute)
collaboration_audit = CollaborationAuditLog(settings.collaboration_audit_storage_path)


def _workspace_payload(workspace) -> dict:
    return {"workspace_id": str(workspace.workspace_id), "name": workspace.name, "owner_id": workspace.owner_id, "metadata": workspace.metadata, "created_at": workspace.created_at.isoformat()}

def _file_payload(file_ref) -> dict:
    return {
        "file_id": str(file_ref.file_id),
        "workspace_id": str(file_ref.workspace_id) if file_ref.workspace_id else None,
        "filename": file_ref.filename,
        "mime_type": file_ref.mime_type,
        "size_bytes": file_ref.size_bytes,
        "metadata": file_ref.metadata,
        "dataset_id": file_ref.metadata.get("dataset_id"),
        "created_at": file_ref.created_at.isoformat(),
    }

def _memory_payload(record) -> dict:
    return {
        "memory_id": str(record.memory_id),
        "workspace_id": str(record.workspace_id) if record.workspace_id else None,
        "content": record.content,
        "tags": list(record.tags),
        "importance": record.importance,
        "memory_kind": record.memory_kind.value,
        "source": record.source,
        "source_id": record.source_id,
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
        "supersedes_id": str(record.supersedes_id) if record.supersedes_id else None,
        "archived": record.archived,
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }

def _require_workspace(workspace_id: UUID):
    try: return workspace_registry.get(workspace_id)
    except WorkspaceNotFoundError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc

def _workspace_context_text(workspace_id: UUID | None) -> str | None:
    return workspace_registry.context(workspace_id).as_text() if workspace_id is not None else None

def _build_task(payload: TaskCreate) -> Task:
    if payload.workspace_id is not None: _require_workspace(payload.workspace_id)
    context_parts = [part for part in (payload.context, _workspace_context_text(payload.workspace_id)) if part]
    return Task(**payload.model_dump(exclude={"context"}), context="\n".join(context_parts) or None)


def _execute_durable_job(job) -> dict:
    payload = TaskCreate(
        objective=job.objective,
        context=job.context,
        workspace_id=job.workspace_id,
        risk_level=job.risk_level,
    )
    task = _build_task(payload).model_copy(
        update={"task_id": job_activity_task_id(job.job_id, job.retries)}
    )
    run, result = production_runtime.start(
        task,
        idempotency_key=f"job:{job.job_id}",
        budget=RunBudget(max_steps=32, max_tool_calls=64, max_retries=8),
        user_id=job.owner_id,
        use_byok=bool(byok_provider_manager.configured(job.owner_id)),
    )
    verification = result.verification
    artifact = artifact_store.put(
        result.execution.output.encode("utf-8"),
        filename="nexus-result.txt",
        artifact_type="execution-result",
        task_id=task.task_id,
        mime_type="text/plain; charset=utf-8",
        metadata={"verified": str(bool(result.state.verification_passed)), "run_id": str(run.run_id), "job_id": str(job.job_id)},
    )
    artifact_registry.register(artifact)
    if job.workspace_id is not None:
        workspace_registry.context(job.workspace_id).add_artifact(artifact.artifact_id)
        workspace_registry.save_context(job.workspace_id)
    run.metadata.setdefault("result", {})["artifact_id"] = str(artifact.artifact_id)
    agent_runtime._persist(run)
    job.run_id = run.run_id
    job.artifact_id = artifact.artifact_id
    job.checkpoint = {**job.checkpoint, "run_id": str(run.run_id), "artifact_id": str(artifact.artifact_id), "verified": bool(result.state.verification_passed)}
    return {
        "run_id": str(run.run_id),
        "task_id": str(task.task_id),
        "model": result.model.model_id,
        "response_id": result.execution.response_id,
        "output": result.execution.output,
        "verification_passed": bool(result.state.verification_passed),
        "verification_checks": dict(verification.checks),
        "verification_issues": [str(item) for item in verification.issues],
        "grounding_score": verification.grounding_score,
        "tool_calls": len(result.execution.tool_calls),
        "events": [event.event_type.value for event in result.events],
        "artifact_id": str(artifact.artifact_id),
    }


job_store = JobStore(settings.job_storage_path)
job_manager = DurableJobManager(job_store, _execute_durable_job, auto_start=not settings.distributed_workers_enabled)

workflow_store = WorkflowStore(settings.workflow_storage_path)
workflow_control = WorkflowControlPlane(workflow_store)
workflow_scheduler = WorkflowScheduler(workflow_store)
workflow_scheduler.start()
agent_workflow_store = AgentWorkflowStore(settings.workflow_storage_path.replace("workflows.sqlite3", "agent_workflows.sqlite3"))
agent_orchestrator = AgentWorkflowOrchestrator(agent_workflow_store)
worker_coordinator = WorkerCoordinator(settings.job_storage_path.replace("jobs.sqlite3", "workers.sqlite3"))
evaluation_store = EvaluationIntelligenceStore(settings.job_storage_path.replace("jobs.sqlite3", "evaluation.sqlite3"))
evaluation_control = EvaluationControlPlane(evaluation_store)
reliability_store = ReliabilityStore(settings.job_storage_path.replace("jobs.sqlite3", "reliability.sqlite3"))
reliability_control = ReliabilityControlPlane(reliability_store)
governance_store = GovernanceStore(settings.job_storage_path.replace("jobs.sqlite3", "governance.sqlite3"))
governance_guard = GovernanceGuard(governance_store, settings.governance_enforced)
collaboration_runtime = CollaborationRuntime(agent_orchestrator, job_manager, collaboration_audit)
distributed_bridge = DistributedExecutionBridge(job_store, worker_coordinator)
phase_control_plane = PhaseControlPlane(collaboration_runtime, distributed_bridge, governance_store, collaboration_audit)
platform_db = settings.job_storage_path.replace("jobs.sqlite3", "platform.sqlite3")
resource_graph = ResourceGraphStore(platform_db)
execution_trace = ExecutionTrace(event_store)
identity_store = IdentityStore(platform_db)
adaptive_planner = AdaptivePlanner()
specialist_registry = SpecialistRegistry()
for item in (Specialist("general","General Agent",("general",)), Specialist("researcher","Research Agent",("research","citations")), Specialist("data-scientist","Data Scientist",("data","csv","ml")), Specialist("developer","Developer Agent",("code","github")), Specialist("document-analyst","Document Analyst",("document","pdf"))):
    specialist_registry.register(item)
connector_registry = ConnectorRegistry()
for item in (Connector("github","GitHub",("read_repo","write_pr"),"oauth"), Connector("google-drive","Google Drive",("read_file","write_file"),"oauth"), Connector("slack","Slack",("read_messages","send_message"),"oauth")):
    connector_registry.register(item)
analytics_engine = AnalyticsEngine(event_store)
cost_ledger = CostLedger(platform_db)
security_policy = SecurityPolicyEngine()
multimodal_registry = MultimodalRegistry()
developer_workflow = DeveloperWorkflow()
platform_release_checker = PlatformReleaseChecker()
backup_stores = {
    "runs": settings.run_storage_path,
    "jobs": settings.job_storage_path,
    "workflows": settings.workflow_storage_path,
    "agent_workflows": settings.workflow_storage_path.replace("workflows.sqlite3", "agent_workflows.sqlite3"),
    "workers": settings.job_storage_path.replace("jobs.sqlite3", "workers.sqlite3"),
    "evaluation": settings.job_storage_path.replace("jobs.sqlite3", "evaluation.sqlite3"),
    "reliability": settings.job_storage_path.replace("jobs.sqlite3", "reliability.sqlite3"),
    "governance": settings.job_storage_path.replace("jobs.sqlite3", "governance.sqlite3"),
    "artifacts": settings.artifact_registry_path,
    "collaboration_audit": settings.collaboration_audit_storage_path,
}

def _workflow_condition_context(w) -> dict:
    return {
        "workflow": {"status": w.status, "objective": w.objective},
        "steps": {
            step.step_id: {
                "status": step.status.value,
                "result": step.result,
                "error": step.error,
            }
            for step in w.steps
        },
    }


def _sync_workflow(w):
    if w.status in {"paused", "scheduled"}:
        return w

    changed = False
    event_type = "workflow.updated"
    event_detail = "workflow state synchronized"
    event_step_id = None

    for step in w.steps:
        if not step.job_id:
            continue
        job = job_manager.get(step.job_id)
        if job.status.value == "completed" and step.status == WorkflowStepStatus.RUNNING:
            step.status = WorkflowStepStatus.COMPLETED
            step.result = job.result or {}
            step.error = None
            changed = True
            event_type = "workflow.step.completed"
            event_detail = "workflow step completed"
            event_step_id = step.step_id
        elif job.status.value == "failed" and step.status == WorkflowStepStatus.RUNNING:
            step.status = WorkflowStepStatus.FAILED
            step.error = job.error
            changed = True
            event_type = "workflow.step.failed"
            event_detail = "workflow step failed"
            event_step_id = step.step_id

    by_id = {step.step_id: step for step in w.steps}
    for step in w.steps:
        if step.status != WorkflowStepStatus.PENDING:
            continue
        dependencies = [by_id[dependency_id] for dependency_id in step.depends_on]
        if any(dependency.status in {WorkflowStepStatus.FAILED, WorkflowStepStatus.SKIPPED} for dependency in dependencies):
            step.status = WorkflowStepStatus.SKIPPED
            step.error = "Dependency failed or was skipped"
            changed = True
            event_type = "workflow.step.skipped"
            event_detail = "workflow step blocked by a failed dependency"
            event_step_id = step.step_id

    context = _workflow_condition_context(w)
    for step in ready_steps(w):
        if step.condition and not evaluate_condition(step.condition, context):
            step.status = WorkflowStepStatus.SKIPPED
            step.error = "Condition evaluated to false"
            changed = True
            event_type = "workflow.step.skipped"
            event_detail = "workflow step condition evaluated to false"
            event_step_id = step.step_id
            context = _workflow_condition_context(w)
            continue
        job = job_manager.submit(
            step.objective,
            owner_id=w.owner_id,
            risk_level=step.risk_level,
            workspace_id=w.workspace_id,
        )
        step.job_id = job.job_id
        step.status = WorkflowStepStatus.RUNNING
        changed = True
        event_type = "workflow.step.started"
        event_detail = "workflow step submitted to durable job queue"
        event_step_id = step.step_id
        context = _workflow_condition_context(w)

    previous_status = w.status
    if w.steps and all(s.status in {WorkflowStepStatus.COMPLETED, WorkflowStepStatus.SKIPPED} for s in w.steps):
        w.status = "completed"
    elif any(s.status == WorkflowStepStatus.FAILED for s in w.steps):
        w.status = "failed"
    elif any(s.status == WorkflowStepStatus.RUNNING for s in w.steps):
        w.status = "running"

    if w.status != previous_status:
        changed = True
        event_type = "workflow.completed" if w.status == "completed" else "workflow.failed" if w.status == "failed" else "workflow.running"
        event_detail = f"workflow transitioned to {w.status}"
        event_step_id = None

    if changed:
        workflow_store.save(w, event_type=event_type, detail=event_detail, step_id=event_step_id)
    return w


@app.get("/api/v1/workflows/templates")
def workflow_templates():
    return [{"template_id": k, **{x: y for x, y in v.items() if x != "steps"}, "steps": v["steps"]} for k, v in WORKFLOW_TEMPLATES.items()]


@app.get("/api/v1/workflows")
def list_workflows(limit: int = 100):
    return [workflow_payload(_sync_workflow(w), workflow_store) for w in workflow_store.list(limit)]


@app.post("/api/v1/workflows", status_code=201)
def create_workflow(payload: WorkflowCreate, x_user_id: str = Header(default="local-user", alias="X-User-Id")):
    steps = [WorkflowStep(s.step_id, s.objective, s.depends_on, s.condition, s.risk_level.value) for s in payload.steps]
    try:
        validate_workflow(steps)
    except WorkflowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if payload.workspace_id:
        _require_workspace(payload.workspace_id)
    w = Workflow(
        uuid4(),
        payload.name.strip(),
        payload.objective,
        x_user_id.strip() or "local-user",
        payload.workspace_id,
        steps=steps,
        schedule=payload.schedule,
    )
    if w.schedule:
        w.status = "scheduled"
    workflow_store.save(w, event_type="workflow.created", detail="workflow created")
    return workflow_payload(_sync_workflow(w), workflow_store)


@app.get("/api/v1/workflows/metrics")
def workflow_metrics_summary(limit: int = 500) -> dict:
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return workflow_metrics(workflow_store.list(limit))


@app.get("/api/v1/workflows/{workflow_id}/health")
def workflow_health_summary(workflow_id: UUID) -> dict:
    w = workflow_store.get(workflow_id)
    if not w:
        raise HTTPException(status_code=404, detail="unknown workflow")
    return workflow_health(_sync_workflow(w))


@app.get("/api/v1/workflows/{workflow_id}/commands")
def workflow_command_history(workflow_id: UUID, limit: int = 50) -> list[dict]:
    if not workflow_store.get(workflow_id):
        raise HTTPException(status_code=404, detail="unknown workflow")
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    return [
        {
            "command_id": str(command.command_id),
            "workflow_id": str(command.workflow_id),
            "action": command.action,
            "step_id": command.step_id,
            "idempotency_key": command.idempotency_key,
            "status": command.status,
            "detail": command.detail,
            "created_at": command.created_at.isoformat(),
        }
        for command in workflow_control.history(workflow_id, limit)
    ]


@app.post("/api/v1/workflows/{workflow_id}/commands")
def execute_workflow_command(workflow_id: UUID, payload: dict) -> dict:
    action = str(payload.get("action", "")).strip()
    step_id = payload.get("step_id")
    if step_id is not None:
        step_id = str(step_id).strip() or None
    idempotency_key = payload.get("idempotency_key")
    if idempotency_key is not None:
        idempotency_key = str(idempotency_key).strip()
    try:
        w, command = workflow_control.execute(
            workflow_id,
            action,
            step_id=step_id,
            idempotency_key=idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkflowControlError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if action in {"pause", "resume", "cancel"}:
        for step in w.steps:
            if not step.job_id:
                continue
            try:
                if action == "pause":
                    job_manager.pause(step.job_id)
                elif action == "resume":
                    job_manager.resume(step.job_id)
                else:
                    job_manager.cancel(step.job_id)
            except Exception:
                pass

    return {
        "workflow": workflow_payload(_sync_workflow(w), workflow_store),
        "command": {
            "command_id": str(command.command_id),
            "action": command.action,
            "step_id": command.step_id,
            "idempotency_key": command.idempotency_key,
            "status": command.status,
            "detail": command.detail,
            "created_at": command.created_at.isoformat(),
        },
    }



@app.get("/api/v1/workflows/{workflow_id}")
def get_workflow(workflow_id: UUID):
    w = workflow_store.get(workflow_id)
    if not w:
        raise HTTPException(status_code=404, detail="unknown workflow")
    return workflow_payload(_sync_workflow(w), workflow_store)


@app.get("/api/v1/workflows/{workflow_id}/events")
def workflow_events(workflow_id: UUID, limit: int = 50) -> list[dict]:
    if not workflow_store.get(workflow_id):
        raise HTTPException(status_code=404, detail="unknown workflow")
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    return [
        {
            "sequence": event.sequence,
            "event_id": str(event.event_id),
            "workflow_id": str(event.workflow_id),
            "event_type": event.event_type,
            "status": event.status,
            "step_id": event.step_id,
            "detail": event.detail,
            "created_at": event.created_at.isoformat(),
        }
        for event in workflow_store.events(workflow_id, limit)
    ]


@app.post("/api/v1/workflows/{workflow_id}/pause")
def pause_workflow(workflow_id: UUID):
    w = workflow_store.get(workflow_id)
    if not w:
        raise HTTPException(status_code=404, detail="unknown workflow")
    w.status = "paused"
    workflow_store.save(w, event_type="workflow.paused", detail="workflow paused")
    for step in w.steps:
        if step.job_id:
            try:
                job_manager.pause(step.job_id)
            except Exception:
                pass
    return workflow_payload(w, workflow_store)


@app.post("/api/v1/workflows/{workflow_id}/resume")
def resume_workflow(workflow_id: UUID):
    w = workflow_store.get(workflow_id)
    if not w:
        raise HTTPException(status_code=404, detail="unknown workflow")
    w.status = "running"
    workflow_store.save(w, event_type="workflow.resumed", detail="workflow resumed")
    for step in w.steps:
        if step.job_id:
            try:
                job_manager.resume(step.job_id)
            except Exception:
                pass
    return workflow_payload(_sync_workflow(w), workflow_store)


@app.get("/api/v1/control-plane/phases-59-61")
def phases_59_61_status():
    return phase_control_plane.status()


@app.post("/api/v1/agent-workflows/{workflow_id}/execute")
def execute_agent_workflow(workflow_id: UUID, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        result = collaboration_runtime.dispatch(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "collaboration.dispatch", str(workflow_id), {"dispatch_count": len(result.dispatched)})
    return {"workflow_id": str(result.workflow_id), "dispatched": list(result.dispatched), "active": result.active}


@app.post("/api/v1/agent-workflows/{workflow_id}/sync")
def sync_agent_workflow(workflow_id: UUID, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        result = collaboration_runtime.sync(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "collaboration.sync", str(workflow_id), {"changed": result["changed"]})
    result["workflow"] = agent_workflow_payload(result["workflow"]) if result["workflow"] else None
    return result


@app.post("/api/v1/workers/{worker_id}/claim-next")
def worker_claim_next(worker_id: UUID, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        result = phase_control_plane.worker_claim(worker_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "worker.claim-next", str(worker_id), {"claimed": bool(result)})
    return result or {"claimed": False}


@app.post("/api/v1/workers/leases/{lease_id}/complete")
def worker_complete_lease(lease_id: UUID, payload: dict, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        worker_id = UUID(str(payload.get("worker_id", "")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="worker_id is required") from exc
    try:
        job = distributed_bridge.complete(lease_id, worker_id, payload.get("result") or {})
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "worker.job.complete", str(job.job_id), {"worker_id": str(worker_id), "lease_id": str(lease_id)})
    return job_payload(job)


@app.post("/api/v1/workers/leases/{lease_id}/fail")
def worker_fail_lease(lease_id: UUID, payload: dict, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        worker_id = UUID(str(payload.get("worker_id", "")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="worker_id is required") from exc
    error = str(payload.get("error", "worker execution failed")).strip()
    if not error:
        raise HTTPException(status_code=422, detail="error is required")
    try:
        job = distributed_bridge.fail(lease_id, worker_id, error)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "worker.job.fail", str(job.job_id), {"worker_id": str(worker_id), "lease_id": str(lease_id)})
    return job_payload(job)

@app.get("/api/v1/agent-workflows")
def list_agent_workflows(limit: int = 100):
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return [agent_workflow_payload(w) for w in agent_workflow_store.list(limit)]

@app.post("/api/v1/agent-workflows", status_code=201)
def create_agent_workflow(payload: AgentWorkflowCreate, x_user_id: str = Header(default="local-user", alias="X-User-Id")):
    items=[AgentWorkItem(item.item_id or uuid4(), item.objective.strip(), item.agent_id.strip(), list(item.depends_on), input_refs=list(item.input_refs)) for item in payload.items]
    try:
        w=agent_orchestrator.create(payload.objective, items, x_user_id, payload.max_parallel)
    except AgentWorkflowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.get("/api/v1/agent-workflows/metrics")
def agent_workflow_metrics(limit: int = 500):
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return agent_orchestrator.metrics(agent_workflow_store.list(limit))

@app.get("/api/v1/agent-workflows/{workflow_id}")
def get_agent_workflow(workflow_id: UUID):
    w=agent_workflow_store.get(workflow_id)
    if not w: raise HTTPException(status_code=404, detail="unknown agent workflow")
    return agent_workflow_payload(w)

@app.get("/api/v1/agent-workflows/{workflow_id}/health")
def get_agent_workflow_health(workflow_id: UUID):
    w=agent_workflow_store.get(workflow_id)
    if not w: raise HTTPException(status_code=404, detail="unknown agent workflow")
    return agent_orchestrator.health(w)

@app.get("/api/v1/agent-workflows/{workflow_id}/events")
def get_agent_workflow_events(workflow_id: UUID, limit: int = 100):
    if not agent_workflow_store.get(workflow_id): raise HTTPException(status_code=404, detail="unknown agent workflow")
    if limit < 1 or limit > 200: raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    return agent_workflow_store.events(workflow_id, limit)

@app.post("/api/v1/agent-workflows/{workflow_id}/dispatch")
def dispatch_agent_workflow(workflow_id: UUID):
    try: selected=agent_orchestrator.dispatch(workflow_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    w=agent_workflow_store.get(workflow_id)
    return {"workflow":agent_workflow_payload(w),"dispatched":[str(x.item_id) for x in selected]}

@app.post("/api/v1/agent-workflows/{workflow_id}/items/{item_id}/complete")
def complete_agent_work_item(workflow_id: UUID, item_id: UUID, payload: dict | None = None):
    try: w=agent_orchestrator.complete(workflow_id,item_id,(payload or {}).get("output_refs",()),(payload or {}).get("provenance"))
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.post("/api/v1/agent-workflows/{workflow_id}/items/{item_id}/fail")
def fail_agent_work_item(workflow_id: UUID, item_id: UUID, payload: dict):
    error=str(payload.get("error","work item failed")).strip()
    if not error: raise HTTPException(status_code=422, detail="error is required")
    try: w=agent_orchestrator.fail(workflow_id,item_id,error)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.post("/api/v1/agent-workflows/{workflow_id}/items/{item_id}/retry")
def retry_agent_work_item(workflow_id: UUID, item_id: UUID):
    try: w=agent_orchestrator.retry(workflow_id,item_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.post("/api/v1/agent-workflows/{workflow_id}/pause")
def pause_agent_workflow(workflow_id: UUID):
    try: w=agent_orchestrator.pause(workflow_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.post("/api/v1/agent-workflows/{workflow_id}/resume")
def resume_agent_workflow(workflow_id: UUID):
    try: w=agent_orchestrator.resume(workflow_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.post("/api/v1/agent-workflows/{workflow_id}/cancel")
def cancel_agent_workflow(workflow_id: UUID):
    try: w=agent_orchestrator.cancel(workflow_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentWorkflowOrchestrationError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent_workflow_payload(w)

@app.get("/api/v1/workers")
def list_workers(limit: int = 100):
    try: return [worker_payload(w) for w in worker_coordinator.list(limit)]
    except ValueError as exc: raise HTTPException(status_code=422, detail=str(exc)) from exc

@app.get("/api/v1/workers/metrics")
def worker_metrics():
    return worker_coordinator.metrics()

@app.post("/api/v1/workers", status_code=201)
def register_worker(payload: dict):
    try: w=worker_coordinator.register(str(payload.get("name","")),payload.get("capabilities",[]))
    except ValueError as exc: raise HTTPException(status_code=422, detail=str(exc)) from exc
    return worker_payload(w)

@app.post("/api/v1/workers/{worker_id}/heartbeat")
def worker_heartbeat(worker_id: UUID):
    try: w=worker_coordinator.heartbeat(worker_id, preserve_status=True)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc
    return worker_payload(w)

@app.post("/api/v1/workers/{worker_id}/drain")
def worker_drain(worker_id: UUID):
    try: w=worker_coordinator.drain(worker_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    return worker_payload(w)

@app.post("/api/v1/workers/{worker_id}/claim/{job_id}")
def worker_claim(worker_id: UUID, job_id: UUID, request: Request):
    decision = governance_guard.require(request, "execute")
    try:
        lease = distributed_bridge.claim_job(worker_id, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "worker.job.claim", str(job_id), {"worker_id": str(worker_id), "lease_id": str(lease.lease_id)})
    return lease.payload()

@app.post("/api/v1/workers/leases/{lease_id}/release")
def worker_release(lease_id: UUID):
    try: return worker_coordinator.release(lease_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc

@app.post("/api/v1/workers/recover-stale")
def worker_recover_stale():
    return {"recovered_leases":worker_coordinator.recover_stale()}

@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "nexus-api", "version": settings.service_version}


@app.get("/api/v1/scale/topology")
def scale_topology() -> dict:
    topology = build_scale_topology(
        state_backend=settings.state_backend,
        queue_backend=settings.queue_backend,
        cache_backend=settings.cache_backend,
        object_storage_backend=settings.object_storage_backend,
    )
    return topology_payload(topology)


def _scale_deployment():
    topology = build_scale_topology(
        state_backend=settings.state_backend,
        queue_backend=settings.queue_backend,
        cache_backend=settings.cache_backend,
        object_storage_backend=settings.object_storage_backend,
    )
    return build_scale_deployment(
        mode=settings.deployment_mode,
        region=settings.deployment_region,
        instance_id=settings.instance_id,
        topology=topology,
    )


@app.get("/api/v1/scale/deployment")
def scale_deployment() -> dict:
    return deployment_payload(_scale_deployment())


@app.get("/api/v1/resilience/backups")
def resilience_backups(limit: int = 20) -> list[dict]:
    try:
        return [backup_payload(item) for item in list_backups(settings.backup_storage_path, limit=limit)]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/v1/resilience/backups")
def resilience_create_backup() -> dict:
    try:
        return backup_payload(create_backup(backup_root=settings.backup_storage_path, stores=backup_stores))
    except BackupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/v1/resilience/backups/{backup_id}/verify")
def resilience_verify_backup(backup_id: str) -> dict:
    try:
        return backup_payload(verify_backup(Path(settings.backup_storage_path) / backup_id))
    except BackupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/v1/production/release")
def production_release() -> dict:
    return release_payload(build_release_manifest(settings))


@app.get("/api/v1/ready")
def readiness() -> dict:
    runtime = production_runtime.health()
    deployment = _scale_deployment()
    manifest = build_release_manifest(settings)
    return production_readiness_payload(
        manifest=manifest,
        runtime_ready=runtime.get("status") == "ready",
        frontend_ready=WEB_ROOT.exists(),
        scale_ready=deployment.ready,
        runtime=runtime,
        scale=deployment_payload(deployment),
    )


@app.get("/api/v1/observability/summary")
def observability_summary() -> dict:
    return {"service": settings.app_name, "version": settings.service_version, **observability.health()}


@app.get("/api/v1/metrics", response_class=Response)
def metrics() -> Response:
    return Response(service_metrics.prometheus(settings.app_name), media_type="text/plain; version=0.0.4")



@app.get("/api/v1/control-center/summary")
def control_center_summary() -> dict:
    deployment = deployment_payload(_scale_deployment())
    runtime = production_runtime.health()
    agents = list_agents()
    audit_stats = collaboration_audit.stats()
    audit_valid, audit_error = collaboration_audit.verify()
    audit = {**audit_stats, "valid": audit_valid, "error": audit_error}
    models = list_models()
    tools = []
    for contract in tool_registry.contracts():
        snapshot = tool_executor.health(contract["name"])
        tools.append({
            **contract,
            "health": {
                "healthy": snapshot.healthy,
                "executions": snapshot.executions,
                "successes": snapshot.successes,
                "failures": snapshot.failures,
                "consecutive_failures": snapshot.consecutive_failures,
                "last_error": snapshot.last_error,
                "last_success_at": snapshot.last_success_at.isoformat() if snapshot.last_success_at else None,
                "disabled_until": snapshot.disabled_until.isoformat() if snapshot.disabled_until else None,
            },
        })
    runs = list_agent_runs()
    runtime["jobs"] = job_manager.stats()
    return build_control_center_summary(
        deployment=deployment,
        runtime=runtime,
        agents=agents,
        audit=audit,
        models=models,
        tools=tools,
        runs=runs,
    )




@app.get("/api/v1/jobs")
def list_jobs(limit: int = 100) -> list[dict]:
    try:
        return [job_payload(job) for job in job_manager.list(limit=limit)]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/jobs/summary")
def job_summary() -> dict:
    return job_manager.stats()


@app.post("/api/v1/jobs", status_code=202)
def create_job(payload: TaskCreate, x_user_id: str = Header(default="local-user", alias="X-User-Id")) -> dict:
    user_id = x_user_id.strip() or "local-user"
    _build_task(payload)
    try:
        product_catalog.consume_run(user_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    job = job_manager.submit(
        payload.objective,
        owner_id=user_id,
        context=payload.context,
        risk_level=payload.risk_level.value,
        workspace_id=payload.workspace_id,
        max_retries=3,
    )
    return job_payload(job)


@app.get("/api/v1/jobs/{job_id}")
def get_job(job_id: UUID) -> dict:
    try:
        return job_payload(job_manager.get(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/jobs/{job_id}/cancel")
def cancel_job(job_id: UUID) -> dict:
    try:
        return job_payload(job_manager.cancel(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/jobs/{job_id}/pause")
def pause_job(job_id: UUID) -> dict:
    try:
        return job_payload(job_manager.pause(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/jobs/{job_id}/resume")
def resume_job(job_id: UUID) -> dict:
    try:
        return job_payload(job_manager.resume(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/jobs/{job_id}/retry")
def retry_job(job_id: UUID) -> dict:
    try:
        return job_payload(job_manager.retry(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/v1/jobs/{job_id}/activity")
def get_job_activity(job_id: UUID, x_user_id: str = Header(default="local-user", alias="X-User-Id")) -> dict:
    try:
        job = job_manager.get(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown job") from exc
    if job.owner_id != (x_user_id.strip() or "local-user"):
        raise HTTPException(status_code=404, detail="Unknown job")

    # Completed jobs recorded before activity support still have their original task_id.
    task_id = job_activity_task_id(job.job_id, job.retries)
    result_task_id = (job.result or {}).get("task_id") if job.terminal else None
    if result_task_id:
        try:
            task_id = UUID(result_task_id)
        except (ValueError, TypeError, AttributeError):
            pass
    records = event_store.task_timeline(task_id, limit=5000)
    return {
        "job_id": str(job.job_id),
        "status": job.status.value,
        "attempt": job.retries + 1,
        "events": public_activity(records),
        "event_count": len(records),
    }


@app.get("/api/v1/jobs/{job_id}/stream")
def stream_job(job_id: UUID):
    def events():
        last = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                job = job_manager.get(job_id)
            except KeyError:
                yield "event: error\\ndata: " + json.dumps({"detail": "unknown job"}) + "\\n\\n"
                return
            payload = job_payload(job)
            state = json.dumps(payload, sort_keys=True)
            if state != last:
                yield "event: job\\ndata: " + state + "\\n\\n"
                last = state
                if job.terminal:
                    return
            else:
                yield ": heartbeat\\n\\n"
            time.sleep(0.5)
        yield "event: timeout\\ndata: " + json.dumps({"job_id": str(job_id)}) + "\\n\\n"
    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.get("/api/v1/agents")
def list_agents() -> list[dict]:
    return [{"agent_id": a.agent_id, "role": a.role.value, "capabilities": list(a.capabilities), "max_steps": a.max_steps} for a in default_agent_registry().list()]


@app.post("/api/v1/agents/collaborate")
def build_collaboration(payload: dict) -> dict:
    objective = str(payload.get("objective", "")).strip()
    requests = tuple(DelegationRequest(str(item.get("objective", "")).strip(), str(item.get("required_capability", "")).strip(), str(item.get("requester", "supervisor")).strip()) for item in payload.get("requests", []))
    try:
        result = AgentSupervisor().build_plan(objective, requests)
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    collaboration_audit.append("plan_created", "supervisor", {"objective": result.plan.objective, "workstream_count": len(result.plan.workstreams), "approval_required": result.approval_required})
    return {"objective": result.plan.objective, "workstreams": [{"workstream_id": str(w.workstream_id), "objective": w.objective, "agent_id": w.agent_id, "dependencies": [str(d) for d in w.dependencies], "status": w.status} for w in result.plan.workstreams], "approval_required": result.approval_required, "rationale": list(result.rationale)}


@app.get("/api/v1/agents/audit")
def collaboration_audit_events(
    limit: int = 100,
    event_type: str | None = None,
    actor: str | None = None,
    before_sequence: int | None = None,
) -> list[dict]:
    try:
        events = collaboration_audit.list(
            limit=limit,
            event_type=event_type,
            actor=actor,
            before_sequence=before_sequence,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return [
        {
            "sequence": event.sequence,
            "event_type": event.event_type,
            "actor": event.actor,
            "payload": event.payload,
            "created_at": event.created_at.isoformat(),
            "previous_hash": event.previous_hash,
            "event_hash": event.event_hash,
        }
        for event in events
    ]


@app.get("/api/v1/agents/audit/summary")
def collaboration_audit_summary() -> dict:
    stats = collaboration_audit.stats()
    valid, error = collaboration_audit.verify()
    return {**stats, "valid": valid, "error": error}


@app.get("/api/v1/agents/audit/verify")
def verify_collaboration_audit() -> dict:
    valid, error = collaboration_audit.verify()
    return {"valid": valid, "error": error, "event_count": len(collaboration_audit.list(limit=2048))}


@app.get("/api/v1/tools")
def list_tools() -> list[dict]:
    """Expose provider-neutral tool contracts for capability discovery."""
    return list(tool_registry.contracts())


@app.get("/api/v1/tools/capabilities")
def list_tool_capabilities() -> dict:
    return {"capabilities": list(tool_registry.capabilities())}


@app.get("/api/v1/tools/{tool_name}")
def get_tool_contract(tool_name: str) -> dict:
    try:
        return tool_registry.get(tool_name).contract()
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/v1/tools/{tool_name}/health")
def get_tool_health(tool_name: str) -> dict:
    try:
        tool_registry.get(tool_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    snapshot = tool_executor.health(tool_name)
    return {
        "tool_name": snapshot.tool_name,
        "healthy": snapshot.healthy,
        "executions": snapshot.executions,
        "successes": snapshot.successes,
        "failures": snapshot.failures,
        "consecutive_failures": snapshot.consecutive_failures,
        "last_error": snapshot.last_error,
        "last_success_at": snapshot.last_success_at.isoformat() if snapshot.last_success_at else None,
        "disabled_until": snapshot.disabled_until.isoformat() if snapshot.disabled_until else None,
    }

def _model_payload(model: ModelSpec) -> dict:
    health = model_health_registry.get(model.key)
    return {
        "key": model.key,
        "model_id": model.model_id,
        "provider": model.provider,
        "tier": model.tier,
        "description": model.description,
        "capabilities": sorted(model.capabilities),
        "reasoning_levels": sorted(model.reasoning_levels),
        "context_window": model.context_window,
        "supports_tools": model.supports_tools,
        "cost_score": model.cost_score,
        "latency_score": model.latency_score,
        "health": {
            "available": health.available,
            "consecutive_failures": health.consecutive_failures,
            "last_error": health.last_error,
            "latency_ms": health.latency_ms,
        },
    }


@app.get("/api/v1/models")
def list_models() -> list[dict]:
    """Expose safe model capability metadata without credentials or provider secrets."""
    models = (*model_registry.all(), *provider_model_specs("groq"), *provider_model_specs("nemotron"), *provider_model_specs("gemini"), *provider_model_specs("anthropic"))
    return [_model_payload(model) for model in models]


@app.get("/api/v1/models/arena")
def model_arena(x_nexus_user_id: str | None = Header(default=None)) -> dict:
    """Return a provider-neutral comparison surface for model evaluation."""
    user_id = (x_nexus_user_id or "").strip() or "local-user"
    configured = set(byok_provider_manager.configured(user_id))
    catalog = (*model_registry.all(), *provider_model_specs("groq"), *provider_model_specs("nemotron"), *provider_model_specs("gemini"), *provider_model_specs("anthropic"))
    models = []
    for model in catalog:
        health = model_health_registry.get(model.key)
        models.append({
            "key": model.key,
            "model_id": model.model_id,
            "provider": model.provider,
            "tier": model.tier,
            "description": model.description,
            "capabilities": sorted(model.capabilities),
            "reasoning_levels": sorted(model.reasoning_levels),
            "context_window": model.context_window,
            "supports_tools": model.supports_tools,
            "cost_score": model.cost_score,
            "latency_score": model.latency_score,
            "configured": model.provider in configured or bool({
                "openai": settings.openai_api_key,
                "groq": settings.groq_api_key,
                "nemotron": settings.nvidia_api_key,
                "gemini": settings.gemini_api_key,
                "anthropic": settings.anthropic_api_key,
            }.get(model.provider)),
            "available": health.available,
            "consecutive_failures": health.consecutive_failures,
            "latency_ms": health.latency_ms,
        })
    return {"models": models, "configured_providers": sorted(configured)}

@app.post("/api/v1/models/arena/run")
def run_model_arena(
    payload: dict,
    x_nexus_user_id: str | None = Header(default=None),
) -> dict:
    """Run one benchmark prompt against selected registered models."""
    user_id = _byok_user(x_nexus_user_id)
    prompt = str(payload.get("prompt", "")).strip()
    if not prompt:
        raise HTTPException(status_code=422, detail="prompt is required")
    if len(prompt) > 10_000:
        raise HTTPException(status_code=422, detail="prompt is too long")
    selected = payload.get("models")
    if not isinstance(selected, list) or not selected:
        raise HTTPException(status_code=422, detail="models must be a non-empty array")
    if len(selected) > 4:
        raise HTTPException(status_code=422, detail="at most 4 models can run per arena")
    expected = payload.get("expected_contains", [])
    if not isinstance(expected, list) or not all(isinstance(item, str) for item in expected):
        raise HTTPException(status_code=422, detail="expected_contains must be an array of strings")
    if len(expected) > 10:
        raise HTTPException(status_code=422, detail="at most 10 expected_contains assertions are allowed")

    catalog = (*model_registry.all(), *provider_model_specs("groq"), *provider_model_specs("nemotron"), *provider_model_specs("gemini"), *provider_model_specs("anthropic"))
    by_key = {model.key: model for model in catalog}
    server_keys = {
        "openai": settings.openai_api_key,
        "groq": settings.groq_api_key,
        "nemotron": settings.nvidia_api_key,
        "gemini": settings.gemini_api_key,
        "anthropic": settings.anthropic_api_key,
    }
    results = []
    for key in selected:
        model = by_key.get(str(key))
        if model is None:
            results.append({"model": str(key), "status": "rejected", "error": "model is not in the registered catalog"})
            continue
        user_configured = model.provider in byok_provider_manager.configured(user_id)
        server_key = server_keys.get(model.provider)
        if not user_configured and not server_key:
            results.append({"model": model.key, "provider": model.provider, "status": "skipped", "error": "provider is not configured"})
            continue
        started = time.perf_counter()
        try:
            if user_configured:
                response = byok_provider_manager.generate(
                    user_id=user_id,
                    model=model,
                    input_items=[{"role": "user", "content": prompt}],
                    tools=[],
                    timeout_seconds=30,
                )
            else:
                response = byok_provider_manager.generate_with_api_key(
                    provider=model.provider,
                    api_key=str(server_key),
                    model=model,
                    input_items=[{"role": "user", "content": prompt}],
                    tools=[],
                    timeout_seconds=30,
                )
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            lowered = response.output.lower()
            matched = [item for item in expected if item.lower() in lowered]
            results.append({
                "model": model.key,
                "model_id": response.model_id,
                "provider": response.provider,
                "status": "completed",
                "latency_ms": latency_ms,
                "output": response.output,
                "output_chars": len(response.output),
                "response_id": response.response_id,
                "assertion_score": (len(matched) / len(expected)) if expected else None,
                "matched_assertions": matched,
            })
        except (ProviderCredentialError, ProviderNotConfiguredError, BYOKProviderError) as exc:
            results.append({
                "model": model.key,
                "provider": model.provider,
                "status": "failed",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": str(exc),
            })
    return {
        "prompt": prompt,
        "expected_contains": expected,
        "results": results,
        "completed": sum(item["status"] == "completed" for item in results),
        "failed": sum(item["status"] == "failed" for item in results),
        "skipped": sum(item["status"] == "skipped" for item in results),
    }


@app.get("/api/v1/models/health")
def list_model_health() -> dict:
    return {
        "models": [
            {
                "key": health.key,
                "provider": health.provider,
                "available": health.available,
                "consecutive_failures": health.consecutive_failures,
                "last_error": health.last_error,
                "latency_ms": health.latency_ms,
            }
            for health in model_health_registry.all()
        ]
    }


@app.get("/api/v1/models/{model_key}")
def get_model(model_key: str) -> dict:
    try:
        model = model_registry.get(model_key)
    except ValueError:
        provider_models = (*provider_model_specs("groq"), *provider_model_specs("nemotron"), *provider_model_specs("gemini"), *provider_model_specs("anthropic"))
        matches = [candidate for candidate in provider_models if candidate.key == model_key]
        if not matches:
            raise HTTPException(status_code=404, detail=f"Unknown model: {model_key}")
        model = matches[0]
    return _model_payload(model)


@app.get("/api/v1/diagnostics")
def diagnostics(x_nexus_user_id: str | None = Header(default=None)) -> dict:
    user_id = (x_nexus_user_id or "").strip() or "local-user"
    configured = byok_provider_manager.configured(user_id)
    preferred = byok_provider_manager.preferred(user_id)
    return {
        "service": settings.app_name,
        "version": settings.service_version,
        "frontend": WEB_ROOT.exists(),
        "configured_providers": list(configured),
        "preferred_provider": preferred,
        "byok_ready": bool(preferred and preferred in configured),
        "server_provider_keys": {"openai": bool(settings.openai_api_key), "groq": bool(settings.groq_api_key), "nemotron": bool(settings.nvidia_api_key), "gemini": bool(settings.gemini_api_key), "anthropic": bool(settings.anthropic_api_key)},
        "job_worker_running": bool(job_manager._thread and job_manager._thread.is_alive()),
        "distributed_workers": settings.distributed_workers_enabled,
    }


@app.get("/api/v1/byok/providers")
def list_byok_providers() -> dict:
    """List supported BYOK providers without exposing credentials."""
    return {"providers": sorted(SUPPORTED_PROVIDERS)}


def _byok_user(user_id: str | None) -> str:
    value = (user_id or "").strip()
    if not value:
        raise HTTPException(status_code=401, detail="X-Nexus-User-ID header is required")
    return value


@app.get("/api/v1/byok/credentials")
def list_byok_credentials(x_nexus_user_id: str | None = Header(default=None)) -> dict:
    user_id = _byok_user(x_nexus_user_id)
    configured = byok_provider_manager.configured(user_id)
    preferred = byok_provider_manager.preferred(user_id)
    return {
        "preferred": preferred,
        "providers": [
            {
                "provider": provider,
                "configured": provider in configured,
                "server_configured": bool({
                    "openai": settings.openai_api_key,
                    "groq": settings.groq_api_key,
                    "nemotron": settings.nvidia_api_key,
                    "gemini": settings.gemini_api_key,
                }.get(provider)),
            }
            for provider in sorted(SUPPORTED_PROVIDERS)
        ],
    }


@app.put("/api/v1/byok/credentials/{provider}")
def configure_byok_credential(
    provider: str,
    payload: dict,
    x_nexus_user_id: str | None = Header(default=None),
) -> dict:
    user_id = _byok_user(x_nexus_user_id)
    api_key = payload.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        raise HTTPException(status_code=422, detail="api_key is required")
    if len(api_key.strip()) < 8:
        raise HTTPException(status_code=422, detail="api_key is too short")
    try:
        masked = byok_provider_manager.configure(user_id, provider, api_key)
    except ProviderCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"provider": provider.strip().lower(), "configured": True, "masked_key": masked}


@app.delete("/api/v1/byok/credentials/{provider}", status_code=204)
def remove_byok_credential(
    provider: str,
    x_nexus_user_id: str | None = Header(default=None),
) -> Response:
    user_id = _byok_user(x_nexus_user_id)
    try:
        byok_provider_manager.credential(user_id, provider)
    except ProviderNotConfiguredError:
        return Response(status_code=204)
    except ProviderCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    byok_provider_manager.remove(user_id, provider)
    return Response(status_code=204)


@app.post("/api/v1/byok/test")
def test_byok_provider(
    payload: dict | None = None,
    x_nexus_user_id: str | None = Header(default=None),
) -> dict:
    """Make one small real provider call so the UI can verify the configured key."""
    user_id = _byok_user(x_nexus_user_id)
    provider = str((payload or {}).get("provider") or byok_provider_manager.preferred(user_id) or "").strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=422, detail="provider is required")
    try:
        specs = provider_model_specs(provider)
        if not specs:
            raise ProviderCredentialError(f"No executable model is registered for provider: {provider}")
        model = specs[0]
        configured = provider in byok_provider_manager.configured(user_id)
        if configured:
            response = byok_provider_manager.generate(
                user_id=user_id,
                model=model,
                input_items=[{"role": "user", "content": "Reply with exactly: NEXUS provider connection OK"}],
                tools=[],
                timeout_seconds=20,
            )
        else:
            server_key = {
                "openai": settings.openai_api_key,
                "groq": settings.groq_api_key,
                "nemotron": settings.nvidia_api_key,
                "gemini": settings.gemini_api_key,
                "anthropic": settings.anthropic_api_key,
            }.get(provider)
            if not server_key:
                raise ProviderNotConfiguredError(f"No API key configured for provider: {provider}")
            response = byok_provider_manager.generate_with_api_key(
                provider=provider,
                api_key=server_key,
                model=model,
                input_items=[{"role": "user", "content": "Reply with exactly: NEXUS provider connection OK"}],
                tools=[],
                timeout_seconds=20,
            )
    except ProviderNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ProviderCredentialError, BYOKProviderError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "provider": response.provider, "model": response.model_id, "response_id": response.response_id, "output": response.output}


@app.post("/api/v1/byok/generate")
def generate_with_byok(
    payload: dict,
    x_nexus_user_id: str | None = Header(default=None),
) -> dict:
    user_id = _byok_user(x_nexus_user_id)
    provider = str(payload.get("provider", "")).strip().lower()
    model_id = str(payload.get("model", "")).strip()
    prompt = str(payload.get("prompt", "")).strip()
    if provider not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=422, detail=f"Unsupported provider: {provider}")
    if not model_id:
        raise HTTPException(status_code=422, detail="model is required")
    if not prompt:
        raise HTTPException(status_code=422, detail="prompt is required")
    if len(prompt) > 20_000:
        raise HTTPException(status_code=422, detail="prompt is too long")
    try:
        model = ModelSpec(
            key=f"byok:{provider}:{model_id}",
            model_id=model_id,
            provider=provider,
            tier="byok",
            description="User-supplied BYOK model",
            capabilities=frozenset({"reasoning", "coding", "research", "tools"}),
            reasoning_levels=frozenset({"low", "medium", "high"}),
            context_window=128_000,
            supports_tools=False,
            cost_score=0,
            latency_score=0,
        )
        response = byok_provider_manager.generate(
            user_id=user_id,
            model=model,
            input_items=[{"role": "user", "content": prompt}],
            tools=[],
            timeout_seconds=30,
        )
    except ProviderNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ProviderCredentialError, BYOKProviderError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "provider": response.provider,
        "model": response.model_id,
        "response_id": response.response_id,
        "output": response.output,
    }



@app.post("/api/v1/memories", status_code=201)
def create_memory(payload: dict) -> dict:
    workspace_id = payload.get("workspace_id")
    try: parsed_workspace = UUID(str(workspace_id)) if workspace_id else None
    except ValueError as exc: raise HTTPException(status_code=422, detail="workspace_id must be a UUID") from exc
    if parsed_workspace is not None: _require_workspace(parsed_workspace)
    tags = payload.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise HTTPException(status_code=422, detail="tags must be an array of strings")
    try:
        record = memory_store.remember(
            str(payload.get("content", "")),
            workspace_id=parsed_workspace,
            tags=tuple(tags),
            importance=float(payload.get("importance", 0.5)),
            memory_kind=MemoryKind(str(payload.get("memory_kind", "fact"))),
            source=str(payload.get("source", "user")),
            source_id=payload.get("source_id"),
        )
    except (TypeError, ValueError) as exc: raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _memory_payload(record)

@app.get("/api/v1/workspaces/{workspace_id}/memories")
def list_memories(workspace_id: UUID) -> list[dict]:
    _require_workspace(workspace_id)
    return [_memory_payload(record) for record in memory_store.list(workspace_id=workspace_id)]

@app.get("/api/v1/workspaces/{workspace_id}/memories/stats")
def memory_stats(workspace_id: UUID) -> dict:
    _require_workspace(workspace_id)
    return {"workspace_id": str(workspace_id), **memory_store.stats(workspace_id=workspace_id)}


@app.post("/api/v1/workspaces/{workspace_id}/memories/recall")
def recall_memories(workspace_id: UUID, payload: dict) -> dict:
    _require_workspace(workspace_id)
    query = str(payload.get("query", "")).strip()
    try: top_k = max(1, min(int(payload.get("top_k", 5)), 20))
    except (TypeError, ValueError) as exc: raise HTTPException(status_code=422, detail="top_k must be an integer") from exc
    try: matches = memory_store.recall_ranked(query, workspace_id=workspace_id, top_k=top_k)
    except ValueError as exc: raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"query": query, "workspace_id": str(workspace_id), "matches": [{**_memory_payload(match.record), "relevance": match.relevance, "confidence": match.confidence} for match in matches]}

@app.post("/api/v1/workspaces/{workspace_id}/memories/{memory_id}/archive")
def archive_memory(workspace_id: UUID, memory_id: UUID) -> dict:
    _require_workspace(workspace_id)
    try:
        record = memory_store.archive(memory_id, workspace_id=workspace_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _memory_payload(record)


@app.post("/api/v1/workspaces/{workspace_id}/memories/{memory_id}/supersede")
def supersede_memory(workspace_id: UUID, memory_id: UUID, payload: dict) -> dict:
    _require_workspace(workspace_id)
    content = str(payload.get("content", "")).strip()
    if not content:
        raise HTTPException(status_code=422, detail="content is required")
    try:
        record = memory_store.supersede(
            memory_id,
            content,
            workspace_id=workspace_id,
            importance=float(payload["importance"]) if "importance" in payload else None,
            source=str(payload.get("source", "user")),
            source_id=payload.get("source_id"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422 if isinstance(exc, ValueError) else 404, detail=str(exc)) from exc
    return _memory_payload(record)


@app.post("/api/v1/workspaces/{workspace_id}/memories/decay")
def decay_memories(workspace_id: UUID, payload: dict) -> dict:
    _require_workspace(workspace_id)
    try:
        records = memory_store.decay(
            workspace_id=workspace_id,
            older_than_days=int(payload.get("older_than_days", 30)),
            amount=float(payload.get("amount", 0.1)),
            minimum_importance=float(payload.get("minimum_importance", 0.0)),
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"updated": [_memory_payload(record) for record in records]}


@app.delete("/api/v1/workspaces/{workspace_id}/memories/{memory_id}", status_code=204)
def delete_memory(workspace_id: UUID, memory_id: UUID) -> Response:
    _require_workspace(workspace_id)
    try: memory_store.forget(memory_id, workspace_id=workspace_id)
    except KeyError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=204)

@app.post("/api/v1/tasks", response_model=TaskResponse, status_code=201)
def create_task(payload: TaskCreate, x_nexus_user_id: str | None = Header(default=None)) -> TaskResponse:
    user_id = _byok_user(x_nexus_user_id) if x_nexus_user_id else None
    preferred_provider = byok_provider_manager.preferred(user_id) if user_id else None
    task = _build_task(payload); route = engine.route_task(task, provider=preferred_provider)
    return TaskResponse(task_id=str(task.task_id), objective=task.objective, status=task.status, risk_level=task.risk_level, created_at=task.created_at.isoformat(), capabilities=task.capabilities, selected_model=route.model.model_id, workspace_id=str(task.workspace_id) if task.workspace_id else None)

def _artifact_payload(artifact) -> dict:
    return {"artifact_id": str(artifact.artifact_id), "artifact_type": artifact.artifact_type, "filename": artifact.filename, "task_id": str(artifact.task_id) if artifact.task_id else None, "mime_type": artifact.mime_type, "size_bytes": artifact.size_bytes, "metadata": artifact.metadata, "created_at": artifact.created_at.isoformat()}


@app.post("/api/v1/artifacts", status_code=201)
async def create_artifact(file: UploadFile = File(...), task_id: UUID | None = None) -> dict:
    filename = Path(file.filename or "").name
    if not filename:
        raise HTTPException(status_code=422, detail="filename cannot be empty")
    payload = await file.read()
    if len(payload) > settings.max_request_body_bytes:
        raise HTTPException(status_code=413, detail="artifact exceeds request size limit")
    artifact = artifact_store.put(payload, filename=filename, task_id=task_id, mime_type=file.content_type, metadata={"source": "user_upload"})
    artifact_registry.register(artifact)
    return _artifact_payload(artifact)


@app.get("/api/v1/artifacts")
def list_artifacts(task_id: UUID | None = None, limit: int = 50) -> list[dict]:
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    return [_artifact_payload(item) for item in artifact_registry.list(task_id=task_id, limit=limit)]


@app.get("/api/v1/artifacts/{artifact_id}")
def get_artifact(artifact_id: UUID) -> dict:
    try:
        return _artifact_payload(artifact_registry.get(artifact_id))
    except ArtifactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/v1/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: UUID) -> Response:
    try:
        artifact = artifact_registry.get(artifact_id)
        payload = artifact_store.get(artifact)
    except ArtifactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=payload, media_type=artifact.mime_type or "application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{artifact.filename}"'})


@app.post("/api/v1/tasks/execute", response_model=ExecutionResponse, status_code=200)
def execute_task(payload: TaskCreate, x_nexus_user_id: str | None = Header(default=None)) -> ExecutionResponse:
    user_id = _byok_user(x_nexus_user_id) if x_nexus_user_id else None
    use_byok = bool(user_id and byok_provider_manager.configured(user_id))
    task = _build_task(payload)
    run, result = agent_runtime.run(task, lambda current_task, control: engine.run(current_task, control=control, user_id=user_id, use_byok=use_byok), budget=RunBudget(max_steps=32, max_tool_calls=64, max_retries=8))
    verification = result.verification
    run.metadata["result"] = {
        "model": result.model.model_id,
        "response_id": result.execution.response_id,
        "output": str(result.execution.output)[:50000],
        "verification_passed": bool(result.state.verification_passed),
        "verification_checks": list(verification.checks),
        "verification_issues": [str(item) for item in verification.issues],
        "grounding_score": verification.grounding_score,
        "tool_calls": len(result.execution.tool_calls),
        "events": [event.event_type.value for event in result.events],
    }
    artifact = artifact_store.put(result.execution.output.encode("utf-8"), filename="nexus-result.txt", artifact_type="execution-result", task_id=task.task_id, mime_type="text/plain; charset=utf-8", metadata={"verified": str(bool(result.state.verification_passed)), "run_id": str(run.run_id)})
    artifact_registry.register(artifact)
    run.metadata["result"]["artifact_id"] = str(artifact.artifact_id)
    agent_runtime._persist(run)
    return ExecutionResponse(
        run_id=str(run.run_id),
        task_id=str(task.task_id), model=result.model.model_id, response_id=result.execution.response_id, output=result.execution.output,
        verification_passed=result.state.verification_passed, verification_checks=verification.checks, verification_issues=list(verification.issues),
        grounding_score=verification.grounding_score,
        grounding=[{"citation": item.citation, "claim": item.claim, "overlap_score": item.overlap_score, "supported": item.supported} for item in verification.grounding],
        tool_calls=len(result.execution.tool_calls), events=[event.event_type.value for event in result.events], artifact_id=str(artifact.artifact_id),
    )

@app.get("/api/v1/runs/{run_id}")
def get_agent_run(run_id: str) -> dict:
    try:
        parsed_run_id = UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="run_id must be a UUID") from exc
    production_run = None
    agent_run = None
    try:
        production_run = production_runtime.status(parsed_run_id)
    except KeyError:
        pass
    try:
        agent_run = agent_runtime.get(parsed_run_id)
    except KeyError:
        pass
    run = agent_run if agent_run and agent_run.status.value in {"cancelled", "completed", "failed"} else production_run or agent_run
    if run is None:
        raise HTTPException(status_code=404, detail=f"Unknown run: {run_id}")
    return _run_payload(run)


@app.get("/api/v1/runs/{run_id}/stream")
def stream_agent_run(run_id: str):
    try:
        parsed_run_id = UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="run_id must be a UUID") from exc

    def events():
        last = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            production_run = None
            agent_run = None
            try:
                production_run = production_runtime.status(parsed_run_id)
            except KeyError:
                pass
            try:
                agent_run = agent_runtime.get(parsed_run_id)
            except KeyError:
                pass
            run = agent_run if agent_run and agent_run.status.value in {"cancelled", "completed", "failed"} else production_run or agent_run
            if run is None:
                yield "event: error\ndata: "+json.dumps({"detail": "unknown run"})+"\n\n"
                return
            payload = _run_payload(run)
            state = json.dumps(payload, sort_keys=True, default=str)
            if state != last:
                yield "event: run\ndata: "+state+"\n\n"
                last = state
                if payload["status"] in {"completed", "failed", "cancelled"}:
                    return
            else:
                yield ": heartbeat\n\n"
            time.sleep(0.5)
        yield "event: timeout\ndata: "+json.dumps({"run_id": run_id})+"\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/v1/events")
def list_execution_events(task_id: str | None = None, event_type: str | None = None, limit: int = 500) -> list[dict]:
    parsed_task_id = None
    if task_id:
        try:
            parsed_task_id = UUID(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="task_id must be a UUID") from exc
    try:
        return [record.as_dict() for record in event_store.list(task_id=parsed_task_id, event_type=event_type, limit=limit)]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/events/summary")
def execution_event_summary(task_id: str | None = None) -> dict:
    parsed_task_id = None
    if task_id:
        try:
            parsed_task_id = UUID(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="task_id must be a UUID") from exc
    return event_store.summary(task_id=parsed_task_id)


@app.get("/api/v1/events/{task_id}")
def execution_event_timeline(task_id: UUID) -> list[dict]:
    return event_store.task_timeline(task_id)


@app.get("/api/v1/runs")
def list_agent_runs() -> list[dict]:
    return [_run_payload(run) for run in agent_runtime.list_runs()]


@app.get("/api/v1/production/health")
def production_health() -> dict:
    runs = production_runtime.list_runs()
    active = sum(1 for run in runs if run.status.value in {"created", "running"})
    failed = sum(1 for run in runs if run.status.value == "failed")
    completed = sum(1 for run in runs if run.status.value == "completed")
    return {"status": "healthy", "runtime": production_runtime.health(), "runs": {"total": len(runs), "active": active, "completed": completed, "failed": failed}}


@app.post("/api/v1/production/tasks/execute", response_model=ExecutionResponse, status_code=200)
def execute_production_task(payload: TaskCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), x_user_id: str = Header(default="local-user", alias="X-User-Id")) -> ExecutionResponse:
    user_id = x_user_id.strip() or "local-user"
    try:
        product_catalog.consume_run(user_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    task = _build_task(payload)
    try:
        run, result = production_runtime.start(task, idempotency_key=idempotency_key, budget=RunBudget(max_steps=32, max_tool_calls=64, max_retries=8), user_id=user_id, use_byok=bool(byok_provider_manager.configured(user_id)))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    verification = result.verification
    return ExecutionResponse(run_id=str(run.run_id), task_id=str(task.task_id), model=result.model.model_id, response_id=result.execution.response_id, output=result.execution.output, verification_passed=result.state.verification_passed, verification_checks=verification.checks, verification_issues=list(verification.issues), grounding_score=verification.grounding_score, grounding=[{"citation": item.citation, "claim": item.claim, "overlap_score": item.overlap_score, "supported": item.supported} for item in verification.grounding], tool_calls=len(result.execution.tool_calls), events=[event.event_type.value for event in result.events])


def _run_payload(run) -> dict:
    return {
        "run_id": str(run.run_id), "task_id": str(run.task_id) if run.task_id else None,
        "status": run.status.value, "task_status": run.task_status.value,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "duration_ms": run.duration_ms, "steps_completed": run.steps_completed,
        "tool_calls": run.tool_calls, "retries": run.retries, "error": run.error,
        "metadata": run.metadata,
    }


@app.post("/api/v1/runs/{run_id}/cancel")
def cancel_agent_run(run_id: str) -> dict:
    try:
        parsed_run_id = UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="run_id must be a UUID") from exc
    try:
        try:
            run = agent_runtime.cancel(parsed_run_id)
        except KeyError:
            run = production_runtime.cancel(parsed_run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "run_id": str(run.run_id),
        "status": run.status.value,
        "task_status": run.task_status.value,
    }


@app.post("/api/v1/research", response_model=ResearchResponse, status_code=200)
def research(payload: ResearchRequest) -> ResearchResponse:
    _require_workspace(payload.workspace_id)
    try:
        result = research_engine.research(payload.question, workspace_id=payload.workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    body = result.as_dict()
    synthesis = body["synthesis"]
    return ResearchResponse(
        question=body["question"], workspace_id=str(payload.workspace_id), queries=body["queries"],
        evidence_count=body["evidence_count"], source_count=synthesis["source_count"],
        document_count=synthesis["document_count"], sources=body["sources"], synthesis=synthesis,
    )

@app.post("/api/v1/datasets", status_code=201)
async def upload_dataset(file: UploadFile = File(...)) -> dict:
    filename = Path(file.filename or "").name; suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in {"csv", "parquet", "json"}: raise HTTPException(status_code=415, detail="Supported dataset formats: csv, parquet, json")
    try: dataset = dataset_workspace.register(await file.read(), filename=filename, file_format=suffix, metadata={"content_type": file.content_type or "application/octet-stream"})
    except ValueError as exc: raise HTTPException(status_code=400, detail=str(exc)) from exc
    resource_graph.upsert(ResourceLink(str(dataset.dataset_id), "global", "dataset", metadata={"artifact_id": str(dataset.artifact_id) if dataset.artifact_id else None}))
    return {"dataset_id": str(dataset.dataset_id), "filename": dataset.filename, "file_format": dataset.file_format, "size_bytes": dataset.size_bytes, "artifact_id": str(dataset.artifact_id) if dataset.artifact_id else None, "metadata": dataset.metadata}

@app.post("/api/v1/workspaces", status_code=201)
def create_workspace(payload: dict) -> dict:
    name = str(payload.get("name", "Workspace")); owner_id = payload.get("owner_id"); metadata = payload.get("metadata")
    if metadata is not None and not isinstance(metadata, dict): raise HTTPException(status_code=422, detail="metadata must be an object")
    try: workspace = workspace_registry.create(name=name, owner_id=owner_id, metadata=metadata)
    except ValueError as exc: raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _workspace_payload(workspace)

@app.get("/api/v1/workspaces")
def list_workspaces() -> list[dict]: return [_workspace_payload(workspace) for workspace in workspace_registry.list()]

@app.get("/api/v1/workspaces/{workspace_id}")
def get_workspace(workspace_id: UUID) -> dict: return _workspace_payload(_require_workspace(workspace_id))

@app.post("/api/v1/workspaces/{workspace_id}/files", status_code=201)
async def upload_workspace_file(
    workspace_id: UUID,
    file: UploadFile = File(...),
    x_user_id: str = Header(default="local-user", alias="X-User-Id"),
) -> dict:
    _require_workspace(workspace_id)
    filename = Path(file.filename or "").name
    if not filename:
        raise HTTPException(status_code=422, detail="filename cannot be empty")
    user_id = x_user_id.strip() or "local-user"
    plan = next(item for item in product_catalog.plans() if item.plan_id == product_catalog.profile(user_id).plan_id)
    payload_bytes = await file.read()
    if len(payload_bytes) > plan.max_file_bytes:
        raise HTTPException(status_code=413, detail="file exceeds the active product plan limit")

    suffix = Path(filename).suffix.lower().lstrip(".")
    dataset = None
    try:
        product_catalog.consume_file(user_id)
        file_ref = file_store.put(
            payload_bytes,
            filename=filename,
            workspace_id=workspace_id,
            mime_type=file.content_type,
        )
        file_registry.register(file_ref)
        resource_graph.upsert(ResourceLink(str(file_ref.file_id), str(workspace_id), "file", owner_id=user_id, metadata={"filename": filename}))
        workspace_registry.context(workspace_id).add_file(file_ref.file_id)
        workspace_registry.save_context(workspace_id)

        # Tabular uploads are first-class datasets as well as workspace files.
        if suffix in {"csv", "parquet", "json"}:
            dataset = dataset_workspace.register(
                payload_bytes,
                filename=filename,
                file_format=suffix,
                metadata={
                    "content_type": file.content_type or "application/octet-stream",
                    "workspace_id": str(workspace_id),
                    "file_id": str(file_ref.file_id),
                },
            )
            workspace_registry.context(workspace_id).add_dataset(dataset.dataset_id)
            workspace_registry.save_context(workspace_id)
            file_ref.metadata["dataset_id"] = str(dataset.dataset_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        **_file_payload(file_ref),
        "dataset_id": str(dataset.dataset_id) if dataset else None,
        "dataset_ready": dataset is not None,
    }

@app.get("/api/v1/workspaces/{workspace_id}/files")
def list_workspace_files(workspace_id: UUID) -> list[dict]:
    _require_workspace(workspace_id)
    return [_file_payload(f) for f in file_registry.list(workspace_id=workspace_id)]

@app.get("/api/v1/workspaces/{workspace_id}/files/{file_id}")
def download_workspace_file(workspace_id: UUID, file_id: UUID) -> Response:
    _require_workspace(workspace_id)
    try: file_ref = file_registry.get(file_id, workspace_id=workspace_id); data = file_store.get(file_ref)
    except NexusFileNotFoundError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=data, media_type=file_ref.mime_type or "application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{file_ref.filename}"'})

@app.delete("/api/v1/workspaces/{workspace_id}/files/{file_id}", status_code=204)
def delete_workspace_file(workspace_id: UUID, file_id: UUID) -> Response:
    _require_workspace(workspace_id)
    try: file_ref = file_registry.get(file_id, workspace_id=workspace_id)
    except NexusFileNotFoundError as exc: raise HTTPException(status_code=404, detail=str(exc)) from exc
    file_store.delete(file_ref); file_registry.remove(file_id, workspace_id=workspace_id); workspace_registry.context(workspace_id).remove_file(file_id); workspace_registry.save_context(workspace_id); return Response(status_code=204)

@app.post("/api/v1/workspaces/{workspace_id}/documents", status_code=201)
async def upload_workspace_document(workspace_id: UUID, file: UploadFile = File(...)) -> dict:
    _require_workspace(workspace_id); filename = Path(file.filename or "").name
    if not filename: raise HTTPException(status_code=422, detail="filename cannot be empty")
    try:
        document, chunk_count = knowledge_engine.ingest(await file.read(), filename=filename, workspace_id=workspace_id, metadata={"content_type": file.content_type or "application/octet-stream"}); workspace_registry.context(workspace_id).add_document(document.document_id)
        workspace_registry.save_context(workspace_id)
    except DocumentParseError as exc: raise HTTPException(status_code=415, detail=str(exc)) from exc
    return {"document_id": str(document.document_id), "workspace_id": str(workspace_id), "filename": document.filename, "file_format": document.file_format, "size_bytes": document.size_bytes, "artifact_id": str(document.artifact_id) if document.artifact_id else None, "chunk_count": chunk_count, "metadata": document.metadata}

@app.get("/api/v1/workspaces/{workspace_id}/documents")
def list_workspace_documents(workspace_id: UUID) -> list[dict]:
    _require_workspace(workspace_id); return [{"document_id": str(document_id)} for document_id in workspace_registry.context(workspace_id).document_ids]

@app.post("/api/v1/workspaces/{workspace_id}/search")
def search_workspace(workspace_id: UUID, payload: dict) -> dict:
    _require_workspace(workspace_id); query = str(payload.get("query", "")).strip()
    try: top_k = max(1, min(int(payload.get("top_k", 5)), 20))
    except (TypeError, ValueError) as exc: raise HTTPException(status_code=422, detail="top_k must be an integer") from exc
    document_id = payload.get("document_id")
    try: parsed_document_id = UUID(str(document_id)) if document_id else None
    except ValueError as exc: raise HTTPException(status_code=422, detail="document_id must be a UUID") from exc
    if parsed_document_id is not None and parsed_document_id not in workspace_registry.context(workspace_id).document_ids: raise HTTPException(status_code=404, detail="Document does not belong to the requested workspace")
    return knowledge_engine.search(query, workspace_id=workspace_id, top_k=top_k, document_id=parsed_document_id).as_dict()


@app.post("/api/v1/evaluations/runs", status_code=201)
def create_evaluation_run(payload: dict) -> dict:
    suite_name = str(payload.get("suite_name", "")).strip()
    suite_version = str(payload.get("suite_version", "")).strip()
    report = payload.get("report")
    if not suite_name or not suite_version or not isinstance(report, dict):
        raise HTTPException(status_code=422, detail="suite_name, suite_version, and report object are required")
    try:
        run = evaluation_store.save_run(suite_name, suite_version, report, payload.get("metadata") or {}, payload.get("run_id"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"run_id": run.run_id, "suite_name": run.suite_name, "suite_version": run.suite_version,
            "report": run.report, "metadata": run.metadata, "created_at": run.created_at}


@app.get("/api/v1/evaluations/runs")
def list_evaluation_runs(suite_name: str | None = None, limit: int = 100) -> list[dict]:
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return [{"run_id": r.run_id, "suite_name": r.suite_name, "suite_version": r.suite_version,
             "report": r.report, "metadata": r.metadata, "created_at": r.created_at}
            for r in evaluation_store.list_runs(suite_name, limit)]


@app.get("/api/v1/evaluations/runs/{run_id}")
def get_evaluation_run(run_id: str) -> dict:
    run = evaluation_store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown evaluation run")
    return {"run_id": run.run_id, "suite_name": run.suite_name, "suite_version": run.suite_version,
            "report": run.report, "metadata": run.metadata, "created_at": run.created_at}


@app.get("/api/v1/evaluations/runs/{run_id}/compare/{baseline_run_id}")
def compare_evaluation_runs(run_id: str, baseline_run_id: str) -> dict:
    current = evaluation_store.get_run(run_id)
    baseline = evaluation_store.get_run(baseline_run_id)
    if current is None or baseline is None:
        raise HTTPException(status_code=404, detail="unknown evaluation run")
    if (current.suite_name, current.suite_version) != (baseline.suite_name, baseline.suite_version):
        raise HTTPException(status_code=409, detail="evaluation suites do not match")
    return compare_reports(baseline.report, current.report)


@app.get("/api/v1/evaluations/trends")
def evaluation_trends(suite_name: str | None = None, limit: int = 50) -> dict:
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    return trend_summary(evaluation_store.list_runs(suite_name, limit))


@app.post("/api/v1/evaluations/telemetry", status_code=201)
def record_evaluation_telemetry(payload: dict) -> dict:
    try:
        event = telemetry_event(
            str(payload.get("component_type", "")),
            str(payload.get("component_id", "")),
            run_id=str(payload["run_id"]) if payload.get("run_id") else None,
            success=bool(payload.get("success", True)),
            latency_ms=float(payload.get("latency_ms", 0)),
            tokens=int(payload.get("tokens", 0)),
            cost_usd=float(payload.get("cost_usd", 0)),
            quality_score=float(payload["quality_score"]) if payload.get("quality_score") is not None else None,
            metadata=payload.get("metadata") or {},
        )
        evaluation_store.save_telemetry(event)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"event_id": event.event_id, "created_at": event.created_at}


@app.get("/api/v1/evaluations/metrics")
def evaluation_component_metrics(component_type: str | None = None, limit: int = 100) -> list[dict]:
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return evaluation_store.component_metrics(component_type, limit)


@app.post("/api/v1/evaluations/gate")
def evaluation_gate(payload: dict) -> dict:
    run_id = str(payload.get("run_id", "")).strip()
    if not run_id:
        raise HTTPException(status_code=422, detail="run_id is required")
    raw = payload.get("policy") or {}
    try:
        policy = EvaluationPolicy(**{key: raw[key] for key in (
            "minimum_pass_rate", "minimum_check_score", "minimum_grounding_score",
            "maximum_pass_rate_drop", "maximum_check_score_drop", "maximum_grounding_score_drop",
        ) if key in raw})
        decision = evaluation_control.gate(run_id, baseline_run_id=payload.get("baseline_run_id"), policy=policy)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return decision.as_dict()


@app.get("/api/v1/evaluations/quality")
def evaluation_quality(suite_name: str | None = None, limit: int = 20) -> dict:
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    return evaluation_control.quality_summary(suite_name=suite_name, limit=limit)


@app.get("/api/v1/reliability/summary")
def reliability_summary() -> dict:
    return reliability_control.snapshot(job_manager=job_manager, worker_coordinator=worker_coordinator, event_store=event_store)


@app.get("/api/v1/reliability/history")
def reliability_history(limit: int = 50) -> list[dict]:
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return [
        {"record_id": item.record_id, "action": item.action, "status": item.status,
         "details": item.details, "created_at": item.created_at}
        for item in reliability_store.list(limit)
    ]


@app.post("/api/v1/reliability/reconcile")
def reliability_reconcile(request: Request) -> dict:
    decision = governance_guard.require(request, "execute")
    try:
        result = reliability_control.reconcile(
            distributed_bridge=distributed_bridge,
            worker_coordinator=worker_coordinator,
            job_manager=job_manager,
            event_store=event_store,
        )
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    governance_guard.audit_mutation(decision, "reliability.reconcile", "control-plane", {
        "recovered_leases": result["recovered_leases"], "recovered_jobs": result["recovered_jobs"]
    })
    return result


@app.post("/api/v1/governance/principals", status_code=201)
def create_governance_principal(payload: dict) -> dict:
    try:
        principal = governance_store.upsert_principal(
            str(payload.get("principal_id", "")),
            str(payload.get("tenant_id", "")),
            str(payload.get("role", "viewer")),
        )
    except GovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    governance_store.audit(principal.tenant_id, principal.principal_id, "principal.upsert", "principal", "allow", {"role": principal.role})
    return governance_payload(principal)


@app.get("/api/v1/governance/principals/{principal_id}")
def get_governance_principal(principal_id: str) -> dict:
    principal = governance_store.get_principal(principal_id)
    if principal is None:
        raise HTTPException(status_code=404, detail="unknown principal")
    return governance_payload(principal)


@app.post("/api/v1/governance/tokens", status_code=201)
def issue_governance_token(payload: dict) -> dict:
    try:
        token, secret = governance_store.issue_token(str(payload.get("principal_id", "")), payload.get("expires_at"))
    except (GovernanceError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    principal = governance_store.get_principal(token.principal_id)
    governance_store.audit(principal.tenant_id if principal else "system", token.principal_id, "token.issue", "access-token", "allow", {"token_id": token.token_id})
    return {"token_id": token.token_id, "principal_id": token.principal_id, "token": secret, "created_at": token.created_at, "expires_at": token.expires_at}


@app.post("/api/v1/governance/tokens/{token_id}/revoke")
def revoke_governance_token(token_id: str) -> dict:
    return {"token_id": token_id, "revoked": governance_store.revoke_token(token_id)}


@app.post("/api/v1/governance/authorize")
def authorize_governance_action(payload: dict) -> dict:
    principal = governance_store.get_principal(str(payload.get("principal_id", "")))
    if principal is None:
        raise HTTPException(status_code=404, detail="unknown principal")
    tenant_id = str(payload.get("tenant_id", "")).strip()
    permission = str(payload.get("permission", "")).strip()
    if not tenant_id or not permission:
        raise HTTPException(status_code=422, detail="tenant_id and permission are required")
    return {"allowed": governance_store.authorize(principal, permission, tenant_id), "principal": governance_payload(principal)}


@app.get("/api/v1/governance/audit")
def governance_audit(tenant_id: str, limit: int = 100) -> list[dict]:
    if not tenant_id.strip():
        raise HTTPException(status_code=422, detail="tenant_id is required")
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    return governance_store.audit_events(tenant_id, limit)
