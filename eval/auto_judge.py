#!/usr/bin/env python3
"""Use an LLM judge to score a completed research evaluation run.

The input run directory is read-only. Every invocation writes a new directory
under ``eval-auto-score-results`` containing the raw judgements, a CSV, and a
human-readable scorecard.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field


ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
load_dotenv(BACKEND_DIR / ".env")

METRICS = ("planning", "search", "evidence", "recovery", "completion", "time")
LABELS = {
    "planning": "问题拆解",
    "search": "搜索相关性",
    "evidence": "结论证据支持",
    "recovery": "中断后恢复",
    "completion": "任务完成",
    "time": "运行时间",
}
DEFAULT_WEIGHTS = {
    "planning": 18, "search": 22, "evidence": 27,
    "recovery": 13, "completion": 10, "time": 10,
}


class MetricJudge(BaseModel):
    score: int | None = Field(default=None, ge=0, le=4)
    status: Literal["scored", "not_tested"]
    reason: str = Field(min_length=1, max_length=900)
    evidence: list[str] = Field(default_factory=list, max_length=5)


class TaskJudge(BaseModel):
    planning: MetricJudge
    search: MetricJudge
    evidence: MetricJudge
    recovery: MetricJudge
    overall_summary: str = Field(min_length=1, max_length=1200)


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 {path}: {exc}") from exc


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def time_score(duration_seconds: float | None, benchmark_seconds: float) -> tuple[int | None, str]:
    if duration_seconds is None:
        return None, "运行记录没有耗时，无法评分。"
    if duration_seconds <= benchmark_seconds:
        return 4, f"{duration_seconds:.1f} 秒，不超过基准 {benchmark_seconds:.0f} 秒。"
    if duration_seconds <= benchmark_seconds * 1.5:
        return 3, f"{duration_seconds:.1f} 秒，在基准的 1.5 倍以内。"
    if duration_seconds <= benchmark_seconds * 2:
        return 2, f"{duration_seconds:.1f} 秒，在基准的 2 倍以内。"
    if duration_seconds <= benchmark_seconds * 3:
        return 1, f"{duration_seconds:.1f} 秒，超过基准的 2 倍但未超过 3 倍。"
    return 0, f"{duration_seconds:.1f} 秒，超过基准的 3 倍。"


def completion_score(record: dict) -> tuple[int, str]:
    """Score end-to-end completion from persisted, user-visible outputs."""
    status = record.get("status")
    report = (record.get("reply") or "").strip()
    sources = record.get("sources") or []
    snapshot = record.get("task_snapshot") or {}
    stages = snapshot.get("stage_status") or {}
    required_stages = ("plan_research", "search_web", "review_evidence", "write_report")
    missing_stages = [stage for stage in required_stages if stages.get(stage) != "completed"]
    if status == "completed" and report and sources and not missing_stages:
        return 4, "任务完成，且计划、搜索、证据审查和报告阶段均完成，已保存报告与来源。"
    if status == "completed" and report:
        return 2, "任务标记完成且有报告，但缺少来源或部分必要阶段的完成记录。"
    if status in {"awaiting_plan", "running", "interrupted"}:
        return 1, f"任务未端到端完成，最终状态为 {status}。"
    return 0, f"任务未完成，最终状态为 {status or 'unknown'}。"


def relevant_events(events: list[dict]) -> list[dict]:
    return [event for event in events if event.get("event") != "report_chunk"]


def make_judge_input(record: dict) -> dict:
    snapshot = record.get("task_snapshot") or {}
    sources = record.get("sources") or []
    compact_sources = [
        {
            "title": item.get("title"), "url": item.get("url"),
            "summary": (item.get("summary") or "")[:700],
            "research_question": item.get("research_question"),
            "evidence_score": item.get("evidence_score"),
            "question_score": item.get("question_score"),
            "published_at": item.get("published_at"),
        }
        for item in sources[:30] if isinstance(item, dict)
    ]
    return {
        "question_id": record.get("question_id"),
        "user_question": record.get("question"),
        "checkpoints": record.get("checkpoints", []),
        "run_status": record.get("status"),
        "failure_reason": record.get("failure_reason"),
        "research_plan": record.get("plan", []),
        "sources": compact_sources,
        "coverage_reviews": snapshot.get("graph_state", {}).get("coverage_reviews", []),
        "report": (record.get("reply") or "")[:18000],
        "events": relevant_events(record.get("stream_events") or []),
        "stage_status": snapshot.get("stage_status", {}),
        "recovery_state": record.get("recovery_state"),
        "resume_attempt": record.get("resume_attempt"),
    }


def make_judge(llm: ChatOpenAI, task_input: dict) -> TaskJudge:
    judge = llm.with_structured_output(TaskJudge, method="function_calling")
    return judge.invoke(
        f"""你是严格、可复核的中文深度研究评测裁判。只能依据给定记录打分；不得补充外部事实，不得因报告写得流畅而忽略来源质量。

每个指标使用 0–4 分：0=缺失或严重错误；1=较差；2=部分达标；3=达标；4=表现好。

评分定义：
1. planning（问题拆解）：计划是否覆盖用户问题与检查点，是否具体、可研究、相互不重复。
2. search（搜索相关性）：来源是否直接相关、来源质量是否足够、是否明显遗漏关键资料；注意题目时间限制，明显超出时限的材料应扣分。
3. evidence（结论证据支持/答案正确性代理）：报告重要结论是否有对应来源支持、是否与来源边界一致、是否区分事实/推断/证据不足；无法用记录验证的事实不可给高分。
4. recovery（中断后恢复）：只有出现 interrupted、resume、resume_claimed、resume_attempt 或 recovery_state 等可观察证据时才评分。没有中断恢复证据必须 status="not_tested"、score=null，绝不能猜测得分。

所有 status="scored" 的项目必须给 0–4 整数；status="not_tested" 必须 score=null。每项 reason 说明判定原因，evidence 用记录中的短证据或字段名。最终 summary 概括优点和主要风险。

待评分记录：
{json.dumps(task_input, ensure_ascii=False)}
"""
    )


def create_output_dir(root: Path, run_id: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    while True:
        path = root / f"{run_id}-auto-{datetime.now():%Y%m%d-%H%M%S-%f}-{uuid4().hex[:6]}"
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue


def aggregate(rows: list[dict], weights: dict[str, float]) -> dict:
    averages: dict[str, float | None] = {}
    counts: dict[str, int] = {}
    for metric in METRICS:
        values = [row["scores"][metric] for row in rows if row["scores"][metric] is not None]
        counts[metric] = len(values)
        averages[metric] = round(sum(values) / len(values), 3) if values else None
    total_weight = sum(weights.values())
    strict = sum(weights[metric] * (averages[metric] or 0) / 4 for metric in METRICS) * 100 / total_weight
    measured_weight = sum(weights[metric] for metric in METRICS if averages[metric] is not None)
    normalized = None
    if measured_weight:
        normalized = sum(
            weights[metric] * averages[metric] / 4
            for metric in METRICS if averages[metric] is not None
        ) * 100 / measured_weight
    return {"averages": averages, "sample_counts": counts,
            "strict_weighted_score": round(strict, 2),
            "measured_normalized_score": round(normalized, 2) if normalized is not None else None}


def main() -> int:
    parser = argparse.ArgumentParser(description="使用评测 agent 自动评分已有研究评测运行")
    parser.add_argument("--run-dir", type=Path, required=True, help="评测运行目录（包含 summary.json）")
    parser.add_argument("--output", type=Path, default=Path("eval-auto-score-results"))
    parser.add_argument("--model", default=os.getenv("EVAL_JUDGE_MODEL") or os.getenv("OPENAI_MODEL"))
    parser.add_argument("--benchmark-seconds", type=float, default=360,
                        help="单题达到时间满分的基准秒数；默认 360")
    parser.add_argument("--weights", default=json.dumps(DEFAULT_WEIGHTS),
                        help="JSON 权重对象，必须含 planning/search/evidence/recovery/completion/time")
    args = parser.parse_args()
    if not args.model or not os.getenv("OPENAI_API_KEY"):
        raise ValueError("需要在 backend/.env 配置 OPENAI_MODEL 与 OPENAI_API_KEY，或用 --model 指定模型")
    try:
        weights = json.loads(args.weights)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--weights 不是有效 JSON: {exc}") from exc
    if set(weights) != set(METRICS) or any(not isinstance(value, (int, float)) or value < 0 for value in weights.values()):
        raise ValueError("--weights 必须恰好包含六项非负权重：" + ", ".join(METRICS))
    if sum(weights.values()) <= 0 or args.benchmark_seconds <= 0:
        raise ValueError("权重和与 --benchmark-seconds 必须大于 0")

    run_dir = args.run_dir.resolve()
    summary = read_json(run_dir / "summary.json")
    run_id = summary.get("run_id", run_dir.name)
    llm = ChatOpenAI(model=args.model, api_key=os.environ["OPENAI_API_KEY"],
                     base_url=os.getenv("OPENAI_BASE_URL") or None, temperature=0)
    output_dir = create_output_dir(args.output.resolve(), run_id)
    rows = []
    for result in summary.get("results", []):
        record = read_json(run_dir / result["result_file"])
        verdict = make_judge(llm, make_judge_input(record))
        time_value, time_reason = time_score(record.get("duration_seconds"), args.benchmark_seconds)
        completion_value, completion_reason = completion_score(record)
        scores = {metric: getattr(verdict, metric).score for metric in METRICS if metric not in {"time", "completion"}}
        scores["completion"] = completion_value
        scores["time"] = time_value
        statuses = {metric: getattr(verdict, metric).status for metric in METRICS if metric not in {"time", "completion"}}
        statuses["completion"] = "scored"
        statuses["time"] = "scored" if time_value is not None else "not_tested"
        reasons = {metric: getattr(verdict, metric).reason for metric in METRICS if metric not in {"time", "completion"}}
        reasons["completion"] = completion_reason
        reasons["time"] = time_reason
        evidence = {metric: getattr(verdict, metric).evidence for metric in METRICS if metric not in {"time", "completion"}}
        stage_status = (record.get("task_snapshot") or {}).get("stage_status", {})
        evidence["completion"] = [f"status={record.get('status')}", f"stage_status={stage_status}"]
        evidence["time"] = [f"duration_seconds={record.get('duration_seconds')}", f"benchmark_seconds={args.benchmark_seconds}"]
        rows.append({"question_id": record.get("question_id"), "task_id": record.get("task_id"),
                     "run_status": record.get("status"), "duration_seconds": record.get("duration_seconds"),
                     "scores": scores, "statuses": statuses, "reasons": reasons,
                     "evidence": evidence, "overall_summary": verdict.overall_summary})

    totals = aggregate(rows, weights)
    output = {"schema_version": 2, "source_run_id": run_id, "source_run_dir": str(run_dir),
              "source_files_modified": False, "scored_at": datetime.now(timezone.utc).isoformat(),
              "judge_model": args.model, "weights": weights, "benchmark_seconds": args.benchmark_seconds,
              "trajectory_evaluation": {"included": False, "reason": "当前 agent 数量少且仅有搜索工具，按评测设计不单列轨迹指标。"},
              "aggregate": totals, "results": rows}
    write_json(output_dir / "auto_scores.json", output)
    with (output_dir / "auto_scores.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=["question_id", "task_id", "run_status", "duration_seconds", *METRICS, "overall_summary"])
        writer.writeheader()
        for row in rows:
            writer.writerow({"question_id": row["question_id"], "task_id": row["task_id"],
                             "run_status": row["run_status"], "duration_seconds": row["duration_seconds"],
                             **row["scores"], "overall_summary": row["overall_summary"]})
    lines = ["# 自动评测结果", "", f"来源运行：`{run_id}`", f"裁判模型：`{args.model}`", "",
             "## 综合评分", "", f"- 严格综合分（未测按 0）：**{totals['strict_weighted_score']:.2f} / 100**",
             f"- 已测指标归一化分：**{totals['measured_normalized_score']:.2f} / 100**" if totals["measured_normalized_score"] is not None else "- 已测指标归一化分：未测",
             "", "| 指标 | 权重 | 平均（0–4） | 样本数 |", "|---|---:|---:|---:|"]
    for metric in METRICS:
        value = totals["averages"][metric]
        lines.append(f"| {LABELS[metric]} | {weights[metric]}% | {'未测' if value is None else f'{value:.2f}'} | {totals['sample_counts'][metric]}/{len(rows)} |")
    lines.extend(["", "轨迹评测：不纳入当前版本（单 agent、单搜索工具）。", "", "## 逐题评分", "",
                  "| 题目 | 拆解 | 搜索 | 证据 | 恢复 | 时间 | 摘要 |", "|---|---:|---:|---:|---:|---:|---|"])
    for row in rows:
        cells = ["未测" if row["scores"][metric] is None else str(row["scores"][metric]) for metric in METRICS]
        summary_text = row["overall_summary"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {row['question_id']} | {' | '.join(cells)} | {summary_text} |")
    lines.extend(["", "各项裁判理由与证据摘录见 `auto_scores.json`；源运行目录未被修改。", ""])
    (output_dir / "auto_scorecard.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"自动评分结果已另存至: {output_dir}")
    print(f"严格综合分: {totals['strict_weighted_score']:.2f}/100")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError) as error:
        print(f"错误: {error}", file=sys.stderr)
        sys.exit(2)
