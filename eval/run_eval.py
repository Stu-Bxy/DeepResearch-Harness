#!/usr/bin/env python3
"""Run the built-in research benchmark and save reviewable task records."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import uuid

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
DEFAULT_QUESTIONS = ROOT / "questions.json"
load_dotenv(ROOT.parent / "backend" / ".env")
MANAGED_API_PROCESS: subprocess.Popen | None = None
MANAGED_API_LOG = None


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def api_call(base_url: str, path: str, method="GET", payload=None, token=None, timeout=900):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(base_url.rstrip("/") + path, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            details = json.loads(raw)
        except json.JSONDecodeError:
            details = raw
        raise ApiError(f"HTTP {exc.code}: {details}", exc.code, details) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ApiError(f"无法连接 API: {exc}") from exc


def parse_sse(response, record):
    """Read SSE frames, retaining raw event data and extracting task/result fields."""
    event_name = "message"
    data_lines = []
    got_plan = False
    keepalive_count = 0
    last_stage = "等待首个节点事件"
    for raw_line in response:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith(":"):
            keepalive_count += 1
            if keepalive_count % 4 == 0:
                print(f"  [SSE] 服务连接正常，当前阶段：{last_stage}", flush=True)
            continue
        if not line:
            if data_lines:
                data = "\n".join(data_lines)
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    payload = {"raw": data}
                record["stream_events"].append({"event": event_name, "data": payload,
                                                "received_at": datetime.now(timezone.utc).isoformat()})
                if event_name == "task" and isinstance(payload, dict):
                    record["task_id"] = payload.get("id") or payload.get("task_id") or record["task_id"]
                elif event_name == "plan":
                    got_plan = True
                    record["plan"] = payload.get("questions", []) if isinstance(payload, dict) else []
                elif event_name == "node" and isinstance(payload, dict):
                    node = payload.get("node", "unknown")
                    status = payload.get("status", "unknown")
                    round_number = payload.get("round")
                    source_count = payload.get("source_count")
                    last_stage = f"{node} {status}"
                    details = []
                    if round_number is not None:
                        details.append(f"round={round_number}")
                    if source_count is not None:
                        details.append(f"sources={source_count}")
                    suffix = f" ({', '.join(details)})" if details else ""
                    print(f"  [node] {last_stage}{suffix}", flush=True)
                elif event_name == "result" and isinstance(payload, dict):
                    record["reply"] = payload.get("report", "")
                    record["sources"] = payload.get("sources", [])
                    record["status"] = "completed"
                elif event_name == "error":
                    record["stream_error"] = payload
                    record["status"] = "failed"
                event_name, data_lines = "message", []
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return got_plan


def open_stream(base_url, path, payload, token, record, timeout):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(base_url.rstrip("/") + path, data=body,
                      headers={"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json",
                               "Accept": "text/event-stream"}, method="POST")
    try:
        response = urlopen(request, timeout=timeout)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw)
        except json.JSONDecodeError:
            detail = raw
        raise ApiError(f"HTTP {exc.code}: {detail}", exc.code, detail) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ApiError(f"无法连接 API: {exc}") from exc
    if "text/event-stream" not in response.headers.get("Content-Type", ""):
        raw = response.read().decode("utf-8", errors="replace")
        response.close()
        raise ApiError(f"服务未返回 SSE 流: {raw[:1000]}")
    try:
        return parse_sse(response, record)
    except (URLError, TimeoutError, OSError) as exc:
        raise ApiError(
            f"SSE 连接中断（task_id={record.get('task_id') or '未知'}）："
            f"{type(exc).__name__}: {exc}"
        ) from exc
    finally:
        response.close()


def login(args):
    if args.token:
        return args.token
    username = args.username or os.getenv("AUTH_USERNAME", "local-user")
    password = args.password or os.getenv("AUTH_PASSWORD")
    if not password:
        raise ApiError("缺少密码；请设置 AUTH_PASSWORD 或使用 --password")
    _, raw = api_call(args.base_url, "/auth/login", "POST",
                      {"username": username, "password": password}, timeout=args.timeout)
    return json.loads(raw)["access_token"]


def task_snapshot(args, token, task_id):
    if not task_id:
        return None
    try:
        _, raw = api_call(args.base_url, f"/research/tasks/{task_id}", token=token, timeout=args.timeout)
        return json.loads(raw)
    except ApiError as exc:
        return {"snapshot_error": str(exc), "status_code": exc.status}


def api_is_reachable(base_url: str) -> tuple[bool, str | None]:
    """Probe FastAPI's generated schema without auth before starting more work."""
    try:
        api_call(base_url, "/openapi.json", timeout=5)
        return True, None
    except ApiError as exc:
        return False, str(exc)


def ensure_local_api(base_url: str, run_dir: Path) -> tuple[bool, str | None]:
    """Keep the local FastAPI service available for the whole evaluation run."""
    global MANAGED_API_PROCESS, MANAGED_API_LOG
    reachable, error = api_is_reachable(base_url)
    if reachable:
        return True, None

    hostname = urlsplit(base_url).hostname
    if hostname not in {"127.0.0.1", "localhost", "::1"}:
        return False, error or "远程 API 不可用，评测器无法自动启动远程服务"

    if MANAGED_API_PROCESS is None or MANAGED_API_PROCESS.poll() is not None:
        backend_dir = ROOT.parent / "backend"
        python_candidates = [
            backend_dir / ".venv" / "Scripts" / "python.exe",
            backend_dir / ".venv" / "bin" / "python",
        ]
        python_exe = next((path for path in python_candidates if path.exists()), Path(sys.executable))
        run_dir.mkdir(parents=True, exist_ok=True)
        if MANAGED_API_LOG is not None:
            MANAGED_API_LOG.close()
        MANAGED_API_LOG = (run_dir / "api.log").open("ab")
        port = urlsplit(base_url).port or 8000
        command = [
            str(python_exe), "-m", "uvicorn", "api.main:app",
            "--host", "127.0.0.1", "--port", str(port),
        ]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        MANAGED_API_PROCESS = subprocess.Popen(
            command,
            cwd=backend_dir,
            stdout=MANAGED_API_LOG,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        print(
            f"[API] 已启动本地 FastAPI（PID {MANAGED_API_PROCESS.pid}），"
            f"服务日志：{run_dir / 'api.log'}",
            flush=True,
        )

    deadline = time.monotonic() + 60
    last_error = error
    while time.monotonic() < deadline:
        if MANAGED_API_PROCESS.poll() is not None:
            break
        reachable, last_error = api_is_reachable(base_url)
        if reachable:
            return True, None
        time.sleep(1)

    log_path = run_dir / "api.log"
    log_tail = ""
    try:
        log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
    except OSError:
        pass
    return False, f"本地 FastAPI 启动失败：{last_error or '未知错误'}；日志：{log_tail}"


def stop_managed_api() -> None:
    global MANAGED_API_PROCESS, MANAGED_API_LOG
    if MANAGED_API_PROCESS is not None and MANAGED_API_PROCESS.poll() is None:
        MANAGED_API_PROCESS.terminate()
        try:
            MANAGED_API_PROCESS.wait(timeout=10)
        except subprocess.TimeoutExpired:
            MANAGED_API_PROCESS.kill()
            MANAGED_API_PROCESS.wait(timeout=5)
    MANAGED_API_PROCESS = None
    if MANAGED_API_LOG is not None:
        MANAGED_API_LOG.close()
        MANAGED_API_LOG = None


def safe_write_json(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def create_unique_run_dir(output_root: Path) -> tuple[str, Path]:
    """Create a fresh run directory atomically; never reuse an existing run path."""
    output_root.mkdir(parents=True, exist_ok=True)
    while True:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + uuid.uuid4().hex[:8]
        run_dir = output_root / run_id
        try:
            run_dir.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        return run_id, run_dir


def write_review_markdown(path: Path, record):
    lines = [f"# {record['question_id']}: {record['question']}", "",
             f"- 状态：{record['status']}", f"- Task ID：{record.get('task_id') or '无'}",
             f"- 耗时：{record.get('duration_seconds')} 秒", "",
             "## 评分检查点", ""]
    lines.extend(f"- [ ] {item}" for item in record.get("checkpoints", []))
    lines.extend(["", "## 研究计划", ""])
    lines.extend(f"{index}. {item}" for index, item in enumerate(record.get("plan", []), 1))
    lines.extend(["", "## 最终报告", "", record.get("reply") or "（暂无报告）", "", "## 来源", ""])
    for source in record.get("sources", []):
        if isinstance(source, dict):
            title = source.get("title") or source.get("url") or "来源"
            url = source.get("url", "")
            question = source.get("research_question", "")
            summary = source.get("summary", "")
            lines.append(f"- [{title}]({url})" + (f"（问题：{question}）" if question else ""))
            if summary:
                lines.append(f"  - {summary}")
        else:
            lines.append(f"- {source}")
    lines.extend(["", "## 运行失败与恢复", "",
                  f"- 失败原因：{record.get('failure_reason') or '无'}",
                  f"- 恢复记录：{json.dumps(record.get('recovery_state') or record.get('resume_attempt'), ensure_ascii=False)}",
                  "", "## 人工评分（每项 0–4）", "",
                  "| 维度 | 分数 |", "|---|---:|",
                  "| 问题拆解 |  |", "| 搜索相关性 |  |",
                  "| 结论证据支持 |  |", "| 中断恢复 |  |", "",
                  "人工备注：", ""])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="逐题运行深度研究评测并导出人工检查材料")
    parser.add_argument("--base-url", default=os.getenv("RESEARCH_API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    parser.add_argument("--output", type=Path, default=Path("eval-results"))
    parser.add_argument("--username", default=os.getenv("AUTH_USERNAME", "local-user"))
    parser.add_argument("--password", help="仅用于本次运行；优先通过 AUTH_PASSWORD 环境变量提供")
    parser.add_argument("--token", help="已有 Bearer token；优先使用 AUTH_PASSWORD 登录")
    parser.add_argument("--timeout", type=int, default=900, help="单次 HTTP 请求超时秒数")
    parser.add_argument("--limit", type=int, help="最多运行前 N 题")
    parser.add_argument("--question-id", action="append", dest="question_ids",
                        help="只运行指定题目 ID；可重复传入该参数")
    parser.add_argument("--no-plan-confirm", action="store_true", help="只生成并保存计划，留在待确认状态")
    parser.add_argument("--resume-interrupted", action="store_true", help="发现任务状态为 interrupted 时调用恢复接口")
    args = parser.parse_args()

    bank = json.loads(args.questions.read_text(encoding="utf-8"))
    questions = bank["questions"]
    if args.question_ids:
        requested = set(args.question_ids)
        known = {question["id"] for question in questions}
        unknown = sorted(requested - known)
        if unknown:
            parser.error("未知题目 ID: " + ", ".join(unknown))
        questions = [question for question in questions if question["id"] in requested]
    if args.limit:
        questions = questions[:args.limit]
    run_id, run_dir = create_unique_run_dir(args.output)
    if args.base_url == "http://127.0.0.1:8000":
        api_ready, api_error = ensure_local_api(args.base_url, run_dir)
        if not api_ready:
            print(api_error, file=sys.stderr)
            stop_managed_api()
            return 1
    try:
        token = login(args)
    except Exception:
        stop_managed_api()
        raise
    summary = []
    service_failure = None

    for index, question in enumerate(questions, 1):
        api_ready, api_error = ensure_local_api(args.base_url, run_dir)
        if not api_ready:
            service_failure = api_error
            print(f"[API] 服务不可用：{api_error}", file=sys.stderr, flush=True)
            for pending in questions[index - 1:]:
                skipped = {
                    "schema_version": 1, "run_id": run_id,
                    "question_id": pending["id"], "category": pending.get("category"),
                    "difficulty": pending.get("difficulty"), "question": pending["question"],
                    "checkpoints": pending.get("checkpoints", []),
                    "started_at": None, "finished_at": None, "task_id": None,
                    "status": "not_started", "duration_seconds": 0,
                    "plan": [], "reply": "", "sources": [], "stream_events": [],
                    "failure_reason": "未发送：" + str(api_error),
                    "task_snapshot": None, "resume_attempt": None,
                    "human_review": {"plan_score": None, "search_score": None,
                                     "evidence_score": None, "recovery_score": None,
                                     "notes": "题目未运行，无法评分。"},
                }
                safe_write_json(run_dir / f"{pending['id']}.json", skipped)
                write_review_markdown(run_dir / f"{pending['id']}.md", skipped)
                summary.append({"question_id": pending["id"], "task_id": None,
                                "status": "not_started", "duration_seconds": 0,
                                "failure_reason": skipped["failure_reason"],
                                "result_file": f"{pending['id']}.json"})
            break
        record = {
            "schema_version": 1, "run_id": run_id, "question_id": question["id"],
            "category": question.get("category"), "difficulty": question.get("difficulty"),
            "question": question["question"], "checkpoints": question.get("checkpoints", []),
            "started_at": datetime.now(timezone.utc).isoformat(), "task_id": None,
            "status": "running", "duration_seconds": None, "plan": [], "reply": "",
            "sources": [], "stream_events": [], "failure_reason": None,
            "task_snapshot": None, "resume_attempt": None,
            "human_review": {"plan_score": None, "search_score": None,
                             "evidence_score": None, "recovery_score": None,
                             "notes": ""},
        }
        started = time.monotonic()
        print(f"[{index}/{len(questions)}] {question['id']}: {question['question']}", flush=True)
        try:
            planned = open_stream(args.base_url, "/research/stream",
                                  {"topic": question["question"], "plan_mode": True},
                                  token, record, args.timeout)
            if planned and not args.no_plan_confirm:
                open_stream(args.base_url,
                            f"/research/tasks/{record['task_id']}/confirm",
                            {"questions": record["plan"]}, token, record, args.timeout)
        except ApiError as exc:
            record["failure_reason"] = str(exc)
            record["status"] = "failed"
        except Exception as exc:  # preserve partial artifacts for unexpected client-side errors
            record["failure_reason"] = f"{type(exc).__name__}: {exc}"
            record["status"] = "failed"

        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        record["task_snapshot"] = task_snapshot(args, token, record["task_id"])
        snapshot = record["task_snapshot"] or {}
        if args.resume_interrupted and snapshot.get("status") == "interrupted":
            try:
                open_stream(args.base_url, f"/research/tasks/{record['task_id']}/resume",
                            {}, token, record, args.timeout)
                record["resume_attempt"] = {"attempted": True, "failure_reason": None}
                record["task_snapshot"] = task_snapshot(args, token, record["task_id"])
                snapshot = record["task_snapshot"] or {}
            except ApiError as exc:
                record["resume_attempt"] = {"attempted": True, "failure_reason": str(exc)}
                if not record["failure_reason"]:
                    record["failure_reason"] = f"恢复失败: {exc}"
            record["recovery_state"] = {"before_resume": "interrupted",
                                         "after_resume": (record["task_snapshot"] or {}).get("status")}
        if record["status"] == "running":
            record["status"] = snapshot.get("status", "unknown")
        if snapshot.get("report") and not record["reply"]:
            record["reply"] = snapshot["report"]
        if snapshot.get("sources") and not record["sources"]:
            record["sources"] = snapshot["sources"]
        if snapshot.get("questions") and not record["plan"]:
            record["plan"] = snapshot["questions"]
        if record.get("stream_error") and not record["failure_reason"]:
            record["failure_reason"] = json.dumps(record["stream_error"], ensure_ascii=False)
            if record["status"] not in {"awaiting_plan", "completed"}:
                record["status"] = "failed"
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        case_path = run_dir / f"{question['id']}.json"
        safe_write_json(case_path, record)
        write_review_markdown(run_dir / f"{question['id']}.md", record)
        summary.append({"question_id": question["id"], "task_id": record["task_id"],
                        "status": record["status"], "duration_seconds": record["duration_seconds"],
                        "failure_reason": record["failure_reason"], "result_file": case_path.name})
        print(f"  status={record['status']} task_id={record['task_id']} "
              f"duration={record['duration_seconds']}s", flush=True)

        # Only check availability when another question remains. A completed
        # final task must not be reported as a failed batch because the API
        # was stopped immediately after its result arrived.
        if index < len(questions):
            reachable, probe_error = ensure_local_api(args.base_url, run_dir)
        else:
            reachable, probe_error = True, None
        if not reachable:
            service_failure = (
                f"API 在处理 {question['id']} 后不可用。该题错误："
                f"{record['failure_reason'] or '无'}；健康检查错误：{probe_error}"
            )
            print("  API 不可用，停止发送后续题目。", flush=True)
            for pending in questions[index:]:
                skipped = {
                    "schema_version": 1, "run_id": run_id,
                    "question_id": pending["id"],
                    "category": pending.get("category"),
                    "difficulty": pending.get("difficulty"),
                    "question": pending["question"],
                    "checkpoints": pending.get("checkpoints", []),
                    "started_at": None, "finished_at": None, "task_id": None,
                    "status": "not_started", "duration_seconds": 0,
                    "plan": [], "reply": "", "sources": [],
                    "stream_events": [],
                    "failure_reason": "未发送：" + service_failure,
                    "task_snapshot": None, "resume_attempt": None,
                    "human_review": {"plan_score": None, "search_score": None,
                                     "evidence_score": None, "recovery_score": None,
                                     "notes": "题目未运行，无法评分。"},
                }
                skipped_path = run_dir / f"{pending['id']}.json"
                safe_write_json(skipped_path, skipped)
                write_review_markdown(run_dir / f"{pending['id']}.md", skipped)
                summary.append({"question_id": pending["id"], "task_id": None,
                                "status": "not_started", "duration_seconds": 0,
                                "failure_reason": skipped["failure_reason"],
                                "result_file": skipped_path.name})
            break

    safe_write_json(run_dir / "summary.json", {
        "run_id": run_id, "base_url": args.base_url,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "service_failure": service_failure,
        "results": summary,
    })
    with (run_dir / "summary.csv").open("w", newline="", encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fieldnames=list(summary[0]) if summary else [])
        if summary:
            writer.writeheader()
            writer.writerows(summary)
    print(f"\n结果已保存到: {run_dir.resolve()}")
    incomplete_statuses = {"failed", "unknown", "not_started"}
    exit_code = 1 if any(row["status"] in incomplete_statuses for row in summary) else 0
    stop_managed_api()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
