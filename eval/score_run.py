#!/usr/bin/env python3
"""Export a separate scored copy of an evaluation run without editing its files."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from uuid import uuid4


DIMENSIONS = ("planning", "search", "evidence", "recovery")
LABELS = {
    "planning": "问题拆解",
    "search": "搜索相关性",
    "evidence": "结论证据支持",
    "recovery": "中断后恢复",
}
DEFAULT_SCORES = Path(__file__).resolve().parent / "score_previous_run.json"


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 JSON 文件 {path}: {exc}") from exc


def validate_scores(score_data, result_ids):
    scores = score_data.get("questions")
    if not isinstance(scores, dict):
        raise ValueError("评分文件必须包含 questions 对象")
    missing = sorted(set(result_ids) - set(scores))
    extra = sorted(set(scores) - set(result_ids))
    if missing or extra:
        details = []
        if missing:
            details.append("缺少题目评分: " + ", ".join(missing))
        if extra:
            details.append("评分文件中有未知题目: " + ", ".join(extra))
        raise ValueError("；".join(details))

    for question_id, ratings in scores.items():
        for dimension in DIMENSIONS:
            value = ratings.get(dimension)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4):
                raise ValueError(f"{question_id}.{dimension} 必须是 0–4 整数或 null（未测）")
    weights = score_data.get("weights", {})
    if any(not isinstance(weights.get(key), (int, float)) or weights[key] < 0 for key in DIMENSIONS):
        raise ValueError("weights 必须为四个维度提供非负数字权重")
    if sum(weights[key] for key in DIMENSIONS) <= 0:
        raise ValueError("评分权重总和必须大于 0")


def safe_write_json(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(
        description="为已有评测运行导出独立评分结果，不修改输入运行目录"
    )
    parser.add_argument("--run-dir", type=Path, required=True, help="包含 summary.json 和逐题 JSON 的运行目录")
    parser.add_argument("--scores", type=Path, default=DEFAULT_SCORES,
                        help="评分 JSON；默认使用随项目提供的上次评分")
    parser.add_argument("--output", type=Path, default=Path("eval-score-results"),
                        help="独立评分结果根目录")
    args = parser.parse_args()

    run_dir = args.run_dir.resolve()
    summary = read_json(run_dir / "summary.json")
    score_data = read_json(args.scores)
    expected_run_id = score_data.get("source_run_id")
    actual_run_id = summary.get("run_id", run_dir.name)
    if expected_run_id and expected_run_id != actual_run_id:
        raise ValueError(
            f"评分文件针对运行 {expected_run_id}，输入目录是运行 {actual_run_id}"
        )
    rows = summary.get("results", [])
    if not rows:
        raise ValueError("summary.json 中没有评测结果")
    validate_scores(score_data, [row["question_id"] for row in rows])

    weights = score_data["weights"]
    rated_rows = []
    per_dimension = {name: [] for name in DIMENSIONS}
    for row in rows:
        question_id = row["question_id"]
        rating = score_data["questions"][question_id]
        result = {
            "question_id": question_id,
            "task_id": row.get("task_id"),
            "run_status": row.get("status"),
            "duration_seconds": row.get("duration_seconds"),
            "scores": {name: rating.get(name) for name in DIMENSIONS},
            "notes": rating.get("notes", ""),
        }
        rated_rows.append(result)
        for dimension in DIMENSIONS:
            if result["scores"][dimension] is not None:
                per_dimension[dimension].append(result["scores"][dimension])

    averages = {
        dimension: (sum(scores) / len(scores) if scores else None)
        for dimension, scores in per_dimension.items()
    }
    dimension_counts = {dimension: len(per_dimension[dimension]) for dimension in DIMENSIONS}
    measured_dimension_count = sum(average is not None for average in averages.values())
    measured_weight = sum(weights[dimension] for dimension in DIMENSIONS if averages[dimension] is not None)
    normalized_score = (
        sum(weights[dimension] * averages[dimension] / 4
            for dimension in DIMENSIONS if averages[dimension] is not None) * 100 / measured_weight
        if measured_weight and measured_dimension_count >= 2 else None
    )
    strict_score = (
        sum(weights[dimension] * (averages[dimension] or 0) / 4 for dimension in DIMENSIONS) * 100
        / sum(weights.values())
    )

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_root = args.output.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    output_dir = output_root / f"{actual_run_id}-scores-{stamp}-{uuid4().hex[:4]}"
    output_dir.mkdir()
    output = {
        "schema_version": 1,
        "source_run_id": summary.get("run_id", run_dir.name),
        "source_run_dir": str(run_dir),
        "source_files_modified": False,
        "scored_at": datetime.now(timezone.utc).isoformat(),
        "weights": weights,
        "question_count": len(rated_rows),
        "dimension_averages": averages,
        "dimension_sample_counts": dimension_counts,
        "strict_weighted_score": round(strict_score, 2),
        "measured_dimensions_normalized_score": round(normalized_score, 2) if normalized_score is not None else None,
        "results": rated_rows,
    }
    safe_write_json(output_dir / "scores.json", output)
    with (output_dir / "scores.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        fields = ["question_id", "task_id", "run_status", "duration_seconds", *DIMENSIONS, "notes"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for result in rated_rows:
            writer.writerow({
                "question_id": result["question_id"], "task_id": result["task_id"],
                "run_status": result["run_status"], "duration_seconds": result["duration_seconds"],
                **result["scores"], "notes": result["notes"],
            })

    lines = ["# 评测评分结果", "", f"来源运行：`{output['source_run_id']}`",
             f"评分时间：{output['scored_at']}", "", "## 维度汇总", "",
             "| 维度 | 权重 | 平均分（0–4） |", "|---|---:|---:|"]
    for dimension in DIMENSIONS:
        average = averages[dimension]
        average_text = "未测" if average is None else f"{average:.2f}"
        lines.append(f"| {LABELS[dimension]} | {weights[dimension]}% | {average_text} |")
    lines.extend(["", "评分覆盖（已评分题数 / 总题数）：",
                  "", "| 维度 | 已评分题数 |", "|---|---:|"])
    for dimension in DIMENSIONS:
        lines.append(f"| {LABELS[dimension]} | {dimension_counts[dimension]} / {len(rated_rows)} |")
    lines.extend(["", f"严格总分（未测维度按 0 计）：**{strict_score:.2f} / 100**",
                  f"已测维度归一化分数：**{normalized_score:.2f} / 100**" if normalized_score is not None else "已测维度归一化分数：覆盖不足，不计算",
                  "", "## 逐题评分", "",
                  "| 题目 | 拆解 | 搜索 | 证据 | 恢复 | 评分依据 |",
                  "|---|---:|---:|---:|---:|---|"])
    for result in rated_rows:
        cells = ["未测" if result["scores"][name] is None else str(result["scores"][name]) for name in DIMENSIONS]
        note = result["notes"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {result['question_id']} | {cells[0]} | {cells[1]} | {cells[2]} | {cells[3]} | {note} |")
    lines.extend(["", "评分由外部评分 JSON 提供。本目录是独立导出；源运行文件保持不变。", ""])
    (output_dir / "scorecard.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"评分结果已另存至: {output_dir}")
    print(f"严格加权总分: {strict_score:.2f}/100")
    if normalized_score is not None:
        print(f"已测维度归一化分数: {normalized_score:.2f}/100")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(2)
