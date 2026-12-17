import logging
import os
from urllib.parse import quote

from core.config import llm
from core.events import emit_node_event, emit_report_chunk
from db.repository import save_graph_checkpoint
from research.state import ResearchState

logger = logging.getLogger(__name__)
MAX_REPORT_SOURCES = max(1, int(os.getenv("MAX_REPORT_SOURCES", "20")))
MAX_REPORT_SOURCE_SUMMARY_CHARS = max(
    100, int(os.getenv("MAX_REPORT_SOURCE_SUMMARY_CHARS", "450"))
)


def format_source_references(sources: list[dict]) -> str:
    if not sources:
        return ""
    lines = ["", "## 参考来源"]
    for source in sources:
        title = source["title"].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        url = quote(source["url"], safe=":/?#@!$&'*,;=%+-._~")
        question = source["research_question"].replace("\n", " ").strip()
        lines.append(f"- [{title}]({url})（对应问题：{question}）")
    return "\n".join(lines)


def write_report(state: ResearchState) -> dict:
    logger.info(
        "node=write_report status=started topic=%r question_count=%d source_result_count=%d",
        state["topic"], len(state["research_questions"]), len(state.get("sources", [])),
    )
    emit_node_event("write_report", "started")
    saved_report = state.get("report", "")
    if saved_report:
        references = format_source_references(state.get("sources", []))
        if references and "## 参考来源" not in saved_report:
            saved_report = f"{saved_report.rstrip()}\n\n{references.lstrip()}"
            save_graph_checkpoint(
                state["task_id"],
                {"report": saved_report, "sources": state.get("sources", [])},
            )
        emit_node_event(
            "write_report", "completed", report_length=len(saved_report),
            source_count=len(state.get("sources", [])),
        )
        return {"report": saved_report, "sources": state.get("sources", [])}
    ranked_sources = sorted(
        state.get("sources", []),
        key=lambda source: (
            source.get("evidence_score", 0) + source.get("question_score", 0),
            source.get("evidence_score", 0),
        ),
        reverse=True,
    )[:MAX_REPORT_SOURCES]
    source_context = "\n\n".join(
        f"标题：{source.get('title', '')}\nURL：{source.get('url', '')}\n"
        f"所属研究问题：{source.get('research_question', '')}\n"
        f"细分问题：{source.get('expanded_question', '')}\n"
        f"实际检索式：{source.get('search_query', '')}\n"
        f"证据评分：{source.get('evidence_score', '未评')}/5\n"
        f"问题匹配评分：{source.get('question_score', '未评')}/5\n"
        f"审查理由：{source.get('score_reason', '')}\n"
        f"日期：{source.get('published_at') or '未识别'}\n"
        f"摘要：{(source.get('summary', '') or '')[:MAX_REPORT_SOURCE_SUMMARY_CHARS]}"
        for source in ranked_sources
    ) or "未找到结构化来源。"
    coverage_reviews = state.get("coverage_reviews", [])
    coverage_context = "\n".join(
        f"- 研究问题：{item['research_question']}；细分问题：{item['expanded_question']}；"
        f"证据覆盖评分：{item['coverage_score']}/5；问题匹配评分：{item['question_score']}/5；"
        f"缺失方面：{', '.join(item.get('missing_aspects', [])) or '无'}"
        for item in coverage_reviews
    ) or "暂无证据审查评分。"
    try:
        chunks = []
        for chunk in llm.stream(
            f"""
你是一名研究报告撰写助手。请根据下面的结构化来源，
撰写一份关于主题的简洁研究报告。

要求：
1. 只根据搜索结果中的信息写作。
2. 搜索结果不足以支持的内容要明确说明，不要自行编造。
3. 使用 Markdown，包含标题和要点。
4. 使用来源时以 [标题](URL) 格式引用，链接必须来自下方结构化来源。
5. 对证据覆盖评分或问题匹配评分低于 3/5 的细分问题，明确写出“证据不充分”，说明缺少什么证据；不得用低分来源支撑确定性结论。
6. 优先依据高分、日期符合要求的来源；报告中的时间范围必须遵守研究问题要求。

研究主题：{state["topic"]}

研究问题：
{chr(10).join("- " + question for question in state["research_questions"])}

结构化来源：
{source_context}

注：展示的是按证据审查得分排序后的前 {len(ranked_sources)} 条来源；完整来源链接会在报告末尾列出。

证据覆盖审查评分（1 至 5）：
{coverage_context}
"""
        ):
            content = chunk.content
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                )
            else:
                text = ""
            if text:
                chunks.append(text)
                emit_report_chunk(text)
    except Exception:
        logger.exception("node=write_report status=failed topic=%r", state["topic"])
        emit_node_event("write_report", "failed")
        raise

    report = "".join(chunks).strip()
    references = format_source_references(state.get("sources", []))
    if references:
        emit_report_chunk(references)
        report = f"{report}\n\n{references.lstrip()}" if report else references.lstrip()

    save_graph_checkpoint(
        state["task_id"], {"report": report, "sources": state.get("sources", [])}
    )
    logger.info(
        "node=write_report status=completed topic=%r report_length=%d",
        state["topic"], len(report),
    )
    emit_node_event(
        "write_report", "completed", report_length=len(report),
        source_count=len(state.get("sources", [])),
    )
    return {"report": report, "sources": state.get("sources", [])}
