from concurrent.futures import ThreadPoolExecutor
from contextvars import Token
from json import dumps
import logging
from queue import Empty, Queue
from threading import Lock
from datetime import datetime, timezone
import os
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from starlette.responses import StreamingResponse

from core.events import research_event_queue, research_task_id
from core.auth import (
    AUTH_USERNAME,
    authenticate_user,
    get_current_user_id,
    issue_access_token,
)
from core.memory import task_memory
from db.database import initialize_database
from db.repository import (
    create_research_task,
    get_research_task,
    list_research_tasks,
    append_research_event,
    append_conversation_message,
    get_working_memory,
    list_research_events,
    update_research_task,
    expire_pending_research_tasks,
    get_plan_expiry_time,
    resolve_research_plan,
    cancel_pending_research_plan,
    claim_interrupted_research_task,
)
from research.graph import research_graph
from research.state import ResearchSource

logger = logging.getLogger(__name__)
router = APIRouter()
research_executor = ThreadPoolExecutor(max_workers=4)
active_task_ids: set[str] = set()
active_task_lock = Lock()
initialize_database(AUTH_USERNAME)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class ResearchRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=128)
    plan_mode: bool = False

    @field_validator("topic")
    @classmethod
    def topic_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("请输入研究主题")
        return value


class ResearchResponse(BaseModel):
    topic: str
    report: str
    sources: list[ResearchSource]


def invoke_research_with_events(
    task_id: str,
    topic: str,
    user_id: str,
    event_queue: Queue | None = None,
    initial_state: dict | None = None,
    resume_from: str = "plan_research",
    pause_after_plan: bool = False,
) -> dict:
    task_token: Token = research_task_id.set(task_id)
    event_token: Token = research_event_queue.set(event_queue)
    update_research_task(task_id, status="running", owner_process_id=os.getpid())
    try:
        state = {
            "topic": topic,
            "task_id": task_id,
            "user_id": user_id,
            "session_id": "",
            "research_questions": [],
            "sources": [],
            "completed_search_questions": [],
            "expanded_questions": [],
            "pending_search_queries": [],
            "coverage_reviews": [],
            "search_round": 0,
            "search_round_active": False,
            "max_search_rounds": 3,
            "coverage_needs_search": False,
            "report": "",
            "resume_from": resume_from,
            "awaiting_confirmation": pause_after_plan,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "working_memory": {"user_questions": [], "recent_messages": []},
            "episodic_memories": [],
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
        if initial_state:
            state.update(initial_state)
        state["topic"] = topic
        state["task_id"] = task_id
        state["resume_from"] = resume_from
        state["session_id"] = state.get("session_id") or ""
        result = research_graph.invoke(state)
        # Persist completion in the worker itself, not in the SSE response
        # generator. A disconnected browser/CLI can cancel that generator while
        # this research thread is still running.
        if event_queue is not None and not pause_after_plan:
            response = {
                "task_id": task_id,
                "topic": result["topic"],
                "report": result["report"],
                "sources": result["sources"],
                "coverage_reviews": result.get("coverage_reviews", []),
            }
            update_research_task(
                task_id, status="completed", current_stage=None,
                report=result["report"], sources=result["sources"], error=None,
                owner_process_id=None,
            )
            append_research_event(task_id, "result", response)
            append_conversation_message(
                user_id, state["session_id"], task_id, "assistant", result["report"]
            )
        return result
    except Exception:
        if event_queue is not None:
            logger.exception("research worker failed task_id=%s", task_id)
            update_research_task(
                task_id, status="failed", current_stage=None, owner_process_id=None,
                error="研究过程中发生错误，请检查服务日志后重试。",
            )
            error_payload = {"detail": "研究过程中发生错误，请检查服务日志后重试。"}
            append_research_event(task_id, "error", error_payload)
            append_conversation_message(
                user_id, state.get("session_id", ""), task_id, "assistant",
                error_payload["detail"],
            )
        raise
    finally:
        research_event_queue.reset(event_token)
        research_task_id.reset(task_token)


@router.post("/auth/login", response_model=LoginResponse)
def login(request: LoginRequest):
    user_id = authenticate_user(request.username, request.password)
    token, expires_in = issue_access_token(user_id)
    return LoginResponse(access_token=token, expires_in=expires_in)


@router.post("/research", response_model=ResearchResponse)
def research(
    request: ResearchRequest,
    user_id: str = Depends(get_current_user_id),
):
    task, initial_state = start_research_task(request, user_id)
    try:
        result = invoke_research_with_events(
            task["id"], request.topic, user_id, initial_state=initial_state
        )
    except Exception as error:
        update_research_task(task["id"], status="failed", error=str(error), owner_process_id=None)
        append_research_event(
            task["id"], "error", {"detail": "研究过程中发生错误，请检查服务日志后重试。"}
        )
        append_conversation_message(
            user_id, task["session_id"], task["id"], "assistant",
            "研究过程中发生错误，请稍后重试。",
        )
        raise
    update_research_task(
        task["id"], status="completed", current_stage=None,
        report=result["report"], sources=result["sources"], error=None,
        owner_process_id=None,
    )
    append_research_event(
        task["id"],
        "result",
        {
            "task_id": task["id"],
            "topic": result["topic"],
            "report": result["report"],
            "sources": result["sources"],
        },
    )
    append_conversation_message(
        user_id, task["session_id"], task["id"], "assistant", result["report"]
    )
    return ResearchResponse(
        topic=result["topic"], report=result["report"], sources=result["sources"]
    )


@router.get("/research/tasks")
def read_research_tasks(user_id: str = Depends(get_current_user_id)):
    return list_research_tasks(user_id)


@router.get("/research/tasks/{task_id}")
def read_research_task(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
):
    expire_pending_research_tasks()
    owned_task = get_research_task(task_id, user_id)
    if owned_task is None:
        raise HTTPException(status_code=404, detail="研究任务不存在")
    task = task_memory.get(task_id) or owned_task
    if task_memory.get(task_id) is None:
        task_memory.put(task_id, owned_task)
    task["events"] = list_research_events(task_id, user_id)
    return task


@router.post("/research/stream")
def research_stream(
    request: ResearchRequest,
    user_id: str = Depends(get_current_user_id),
):
    task, initial_state = start_research_task(request, user_id)
    return stream_research_task(
        task, resume_from="plan_research", state=initial_state,
        pause_after_plan=request.plan_mode,
    )


def start_research_task(request: ResearchRequest, user_id: str) -> tuple[dict, dict]:
    session_id = request.session_id or str(uuid4())
    task = create_research_task(request.topic, user_id, session_id, request.plan_mode)
    append_conversation_message(user_id, session_id, task["id"], "user", request.topic)
    initial_state = {
        "user_id": user_id,
        "session_id": session_id,
        "working_memory": get_working_memory(user_id, session_id),
        "as_of": task["created_at"],
        "created_at": task["created_at"],
    }
    return task, initial_state


def stream_research_task(
    task: dict, resume_from: str, state: dict | None = None, resumed: bool = False,
    pause_after_plan: bool = False,
):
    task_id = task["id"]
    with active_task_lock:
        if task_id in active_task_ids:
            raise HTTPException(status_code=409, detail="该研究任务正在运行")
        active_task_ids.add(task_id)
    if resumed:
        append_research_event(task_id, "resume", {"resume_from": resume_from})
    event_queue: Queue = Queue()
    try:
        future = research_executor.submit(
            invoke_research_with_events,
            task_id,
            task["topic"],
            task["user_id"],
            event_queue,
            state,
            resume_from,
            pause_after_plan,
        )
    except Exception:
        with active_task_lock:
            active_task_ids.discard(task_id)
        if resumed:
            update_research_task(
                task_id,
                status="interrupted",
                current_stage=None,
                owner_process_id=None,
            )
        raise

    def mark_task_inactive(_future) -> None:
        with active_task_lock:
            active_task_ids.discard(task_id)

    future.add_done_callback(mark_task_inactive)

    def stream_events():
        yield f"event: task\ndata: {dumps(task, ensure_ascii=False)}\n\n"
        last_keepalive = monotonic()
        while not future.done() or not event_queue.empty():
            try:
                event = event_queue.get(timeout=0.25)
            except Empty:
                if monotonic() - last_keepalive >= 15:
                    yield ": keep-alive\n\n"
                    last_keepalive = monotonic()
                continue
            last_keepalive = monotonic()
            if event.get("_sse_event") == "report_chunk":
                yield f"event: report_chunk\ndata: {dumps({'text': event['text']}, ensure_ascii=False)}\n\n"
                continue
            yield f"event: node\ndata: {dumps(event, ensure_ascii=False)}\n\n"

        try:
            result = future.result()
        except Exception as error:
            logger.exception("SSE research request failed task_id=%s", task_id)
            # Keep the client-facing failure generic, but persist a bounded,
            # credential-free diagnostic locally so evaluation failures can be
            # investigated without reproducing the full task.
            append_research_event(task_id, "error_detail", {
                "exception_type": type(error).__name__,
                "message": str(error)[:1000],
            })
            error_payload = {"detail": "研究过程中发生错误，请检查服务日志后重试。"}
            yield "event: error\ndata: " + dumps(
                error_payload,
                ensure_ascii=False,
            ) + "\n\n"
            return

        response = {
            "task_id": task_id,
            "topic": result["topic"],
            "report": result["report"],
            "sources": result["sources"],
            "coverage_reviews": result.get("coverage_reviews", []),
        }
        if pause_after_plan:
            expires_at = get_plan_expiry_time()
            update_research_task(
                task_id, status="awaiting_plan", current_stage=None,
                questions=result.get("research_questions", []),
                graph_state={**(task.get("graph_state") or {}), **result,
                             "awaiting_confirmation": True},
                plan_expires_at=expires_at, owner_process_id=None,
            )
            append_research_event(task_id, "plan_ready", {
                "task_id": task_id,
                "questions": result.get("research_questions", []),
                "expires_at": expires_at,
            })
            yield f"event: plan\ndata: {dumps({**response, 'questions': result.get('research_questions', []), 'expires_at': expires_at}, ensure_ascii=False)}\n\n"
            return
        yield f"event: result\ndata: {dumps(response, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream_events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class PlanDecisionRequest(BaseModel):
    questions: list[str] | None = None

    @field_validator("questions")
    @classmethod
    def validate_questions(cls, value):
        if value is None:
            return value
        cleaned = [question.strip() for question in value if question.strip()]
        if not 1 <= len(cleaned) <= 10:
            raise ValueError("研究问题需为 1 到 10 条")
        if any(len(question) > 1000 for question in cleaned):
            raise ValueError("单条研究问题不能超过 1000 字")
        return cleaned


@router.post("/research/tasks/{task_id}/confirm")
def confirm_research_plan(
    task_id: str,
    request: PlanDecisionRequest,
    user_id: str = Depends(get_current_user_id),
):
    expire_pending_research_tasks()
    task = get_research_task(task_id, user_id)
    if task is None:
        raise HTTPException(status_code=404, detail="研究任务不存在")
    if task["status"] == "timed_out":
        raise HTTPException(status_code=410, detail="研究计划已超时，请重新开始")
    if task["status"] != "awaiting_plan":
        raise HTTPException(status_code=409, detail="该任务当前没有待确认的研究计划")
    questions = request.questions or task["questions"]
    if not questions:
        raise HTTPException(status_code=422, detail="研究计划不能为空")
    state = resolve_research_plan(task_id, user_id, questions)
    if state is None:
        task = get_research_task(task_id, user_id)
        if task and task["status"] == "timed_out":
            raise HTTPException(status_code=410, detail="研究计划已超时，请重新开始")
        raise HTTPException(status_code=409, detail="研究计划已被处理，请刷新任务状态")
    task.update({"questions": questions, "graph_state": state, "plan_expires_at": None, "status": "running"})
    return stream_research_task(task, resume_from="search_web", state=state)


@router.post("/research/tasks/{task_id}/cancel")
def cancel_research_plan(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
):
    expire_pending_research_tasks()
    task = get_research_task(task_id, user_id)
    if task is None:
        raise HTTPException(status_code=404, detail="研究任务不存在")
    if task["status"] != "awaiting_plan":
        raise HTTPException(status_code=409, detail="该任务当前没有待确认的研究计划")
    if not cancel_pending_research_plan(task_id, user_id):
        raise HTTPException(status_code=409, detail="研究计划已被处理，请刷新任务状态")
    return {"task_id": task_id, "status": "cancelled"}


@router.post("/research/tasks/{task_id}/resume")
def resume_research_task(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
):
    owned_task = get_research_task(task_id, user_id)
    if owned_task is None:
        raise HTTPException(status_code=404, detail="研究任务不存在")
    if owned_task["status"] != "interrupted":
        raise HTTPException(status_code=409, detail="仅中断的研究任务可以恢复")
    task = claim_interrupted_research_task(task_id, user_id)
    if task is None:
        raise HTTPException(status_code=409, detail="该任务已被恢复或状态已发生变化")

    if not task.get("session_id"):
        session_id = str(uuid4())
        task["session_id"] = session_id
        update_research_task(task_id, session_id=session_id)
        append_conversation_message(user_id, session_id, task_id, "user", task["topic"])

    state = task["graph_state"]
    state.setdefault("topic", task["topic"])
    state.setdefault("research_questions", task["questions"])
    state.setdefault("completed_search_questions", [])
    state.setdefault("sources", task.get("sources", []))
    state.setdefault("report", task.get("report") or "")
    if state.get("search_results") and not state["sources"]:
        # Older checkpoints contain unstructured search text; re-run search to
        # replace it with structured source records before writing the report.
        state["completed_search_questions"] = []
        stage_status = dict(task["stage_status"])
        stage_status["search_web"] = "waiting"
        task["stage_status"] = stage_status
        task["sources"] = []
        state.pop("search_results", None)
        update_research_task(
            task_id,
            stage_status=stage_status,
            current_stage=None,
            sources=[],
            graph_state=state,
        )
    stage_status = task["stage_status"]
    if state.get("research_questions") and not state.get("expanded_questions"):
        # Old checkpoints predate search-query expansion and evidence review.
        resume_from = "search_web"
    elif (
        state.get("coverage_needs_search")
        and int(state.get("search_round", 0)) < int(state.get("max_search_rounds", 3))
    ):
        resume_from = "search_web"
    else:
        resume_from = next(
            (stage for stage in ("plan_research", "search_web", "review_evidence", "write_report")
             if stage_status.get(stage) != "completed"),
            "write_report",
        )
    state["user_id"] = user_id
    state["session_id"] = task["session_id"]
    state["working_memory"] = get_working_memory(user_id, task["session_id"])
    state.setdefault("as_of", task["created_at"])
    state.setdefault("created_at", task["created_at"])
    return stream_research_task(
        task,
        resume_from,
        state,
        resumed=True,
        pause_after_plan=bool(task.get("plan_mode")) and resume_from == "plan_research",
    )
