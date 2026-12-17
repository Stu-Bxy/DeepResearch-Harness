import logging
import os
import time
from collections import defaultdict

from pydantic import BaseModel, Field

from core.config import llm
from core.events import emit_node_event
from db.repository import save_graph_checkpoint
from research.nodes.search import MAX_SEARCH_ROUNDS
from research.state import ResearchState

logger = logging.getLogger(__name__)
MAX_TARGETED_QUERIES_PER_ROUND = 20
# Model gateways can occasionally return a transient upstream error. Retrying
# this idempotent classification request prevents losing an otherwise complete
# research run, while keeping the retry budget explicit and bounded.
EVIDENCE_REVIEW_RETRIES = max(0, int(os.getenv("EVIDENCE_REVIEW_RETRIES", "2")))
EVIDENCE_REVIEW_RETRY_BACKOFF_SECONDS = max(
    0.0, float(os.getenv("EVIDENCE_REVIEW_RETRY_BACKOFF_SECONDS", "1"))
)


class SourceAssessment(BaseModel):
    source_id: str
    evidence_score: int = Field(ge=1, le=5, description="证据质量与结论支撑强度，1最低5最高")
    question_fit_score: int = Field(ge=1, le=5, description="来源与所属细分研究问题的符合程度")
    accepted: bool
    date_acceptable: bool
    reason: str


class QuestionAssessment(BaseModel):
    expanded_question: str
    research_question: str
    evidence_coverage_score: int = Field(ge=1, le=5)
    question_fit_score: int = Field(ge=1, le=5)
    missing_aspects: list[str]
    targeted_queries: list[str]


class EvidenceReview(BaseModel):
    sources: list[SourceAssessment]
    questions: list[QuestionAssessment]


review_llm = llm.with_structured_output(
    EvidenceReview, method="function_calling"
)


def review_evidence(state: ResearchState) -> dict:
    round_number = int(state.get("search_round", 1))
    sources = list(state.get("sources", []))
    expanded_questions = list(state.get("expanded_questions", []))
    emit_node_event("review_evidence", "started", round=round_number,
                    question_count=len(expanded_questions), source_count=len(sources))

    for index, source in enumerate(sources):
        source.setdefault("source_id", f"legacy-{index}")
    sources_for_review = [
        {
            "source_id": item.get("source_id"),
            "url": item.get("url"),
            "title": item.get("title"),
            "summary": (item.get("summary") or "")[:700],
            "research_question": item.get("research_question"),
            "expanded_question": item.get("expanded_question"),
            "search_query": item.get("search_query"),
            "published_at": item.get("published_at"),
        }
        for item in sources
    ]
    questions_for_review = [
        {**item, "date_context": state["topic"]}
        for item in expanded_questions
    ]
    review_prompt = f"""你是一名研究证据审查员。请依据研究主题、核心研究问题、每条 query 的证据目标，以及候选来源的标题和搜索摘要进行严格审查。

重要边界：
- 只能依据输入中的标题、摘要、URL 和发布日期判断；不要把搜索摘要未说明的内容当作事实。
- 本阶段不负责撰写答案、推断结论或评价语言表达，只负责判断来源质量、相关性和证据覆盖情况。
- `research_question` 是最终报告需要回答的核心问题；`expanded_question` 是用于检索某一证据角度的 query。不要把 query 当成新的研究问题。

## 一、逐条审查候选来源

对每个候选来源，返回以下字段：

- `source_id`：必须逐字复制输入的 source_id。
- `evidence_score`：证据质量与对结论的支撑强度，取 1–5 分。
- `question_fit_score`：该来源与其所属核心研究问题及当前 query 证据目标的匹配程度，取 1–5 分。
- `accepted`：是否可作为后续报告证据保留。
- `date_acceptable`：是否满足题目中的明确时间范围；若主题没有明确的时间范围，除非来源明显过时或与主题时间要求冲突，否则为 true。
- `reason`：用一句简短的话说明评分和保留/排除原因。

评分标准：

- 5 分：权威或一手来源，直接回答核心问题或当前证据角度，信息具体、可核查且支撑充分。
- 4 分：可靠且直接相关，能清楚支撑一个重要事实、数据、规则或案例。
- 3 分：部分相关，可作为有限补充，但不能独立支撑核心结论。
- 2 分：弱相关、间接、泛化背景，或证据不足以支持当前问题。
- 1 分：无关、广告、导航页、内容不可判断，或明显不能作为研究证据。

接受规则：

1. 只要来源明显无关、广告营销页、导航聚合页、内容过于空泛、与时间要求冲突，或无法支撑任何相关事实，应设为 `accepted=false`。
2. 不要因为来源来自知名网站就自动接受；必须判断它是否真正服务于所属问题和证据目标。
3. 同一来源可能与主题相关，但若不能服务于它所属的核心研究问题或 query，仍应降低匹配分或拒绝。
4. 题目包含明确年份、截止日期或历史时期时，明显超出范围的来源必须 `date_acceptable=false` 且 `accepted=false`。
5. 无发布日期不等于过期；不得臆造日期，只能说明时间适用性不确定。

## 二、评估核心研究问题的证据覆盖

对每一个输入的 query，都必须返回一项问题审查结果，即使该 query 没有任何可接受来源。

字段要求：

- `expanded_question`：必须逐字复制该输入 query。
- `research_question`：必须逐字复制其对应的核心研究问题。
- `evidence_coverage_score`：对这个 query 所代表的证据角度，现有可接受来源的覆盖程度，取 1–5 分。
- `question_fit_score`：现有可接受来源对该核心研究问题及此证据角度的总体匹配程度，取 1–5 分。
- `missing_aspects`：仍缺少的关键事实、数据、范围、比较对象或来源类型；已充分覆盖则为空列表。
- `targeted_queries`：只有覆盖不足时才给出 1–3 条补充检索式；充分覆盖则为空列表。

覆盖评分标准：

- 5 分：有足够的高质量、直接证据，能够充分覆盖当前 query 的证据目标。
- 4 分：已有可靠直接证据，只有轻微缺口，不影响回答该角度。
- 3 分：已有部分可用证据，可做有限回答，但仍缺少重要细节、数据、权威来源或验证。
- 2 分：仅有弱相关或间接证据，无法可靠回答当前证据角度。
- 1 分：没有可用证据，或没有任何候选来源。

补充检索规则：

1. 只对 `evidence_coverage_score < 3` 或 `question_fit_score < 3` 的 query 生成补充检索式。
2. 补充 query 必须直接针对 `missing_aspects`，并优先寻找缺失的权威来源、原始文件、统计数据、学术证据或具体案例。
3. 不要只把原 query 换一种说法；补充 query 必须改变或收紧证据目标。
4. 不要虚构机构名称、法规名称、年份、数据或结论。
5. 若当前 query 已充分覆盖，`targeted_queries` 必须为空列表。

输出完整覆盖所有候选来源和所有 query 的结构化结果。

研究主题及时间要求：{state['topic']}
细分研究问题：{questions_for_review}
候选来源：{sources_for_review}
"""
    for attempt in range(EVIDENCE_REVIEW_RETRIES + 1):
        try:
            review = review_llm.invoke(review_prompt)
            break
        except Exception as error:
            if attempt >= EVIDENCE_REVIEW_RETRIES:
                raise
            delay = EVIDENCE_REVIEW_RETRY_BACKOFF_SECONDS * (attempt + 1)
            logger.warning(
                "evidence review upstream call failed; retrying attempt=%d/%d "
                "error=%s",
                attempt + 1,
                EVIDENCE_REVIEW_RETRIES,
                str(error)[:240],
            )
            emit_node_event(
                "review_evidence", "retrying", round=round_number,
                attempt=attempt + 1, max_retries=EVIDENCE_REVIEW_RETRIES,
                error_type=type(error).__name__,
            )
            if delay:
                time.sleep(delay)

    assessment_by_id = {item.source_id: item for item in review.sources}
    accepted_sources = []
    for source in sources:
        assessment = assessment_by_id.get(source.get("source_id"))
        if assessment is None:
            continue
        if not assessment.accepted or not assessment.date_acceptable:
            continue
        source.update({
            "evidence_score": assessment.evidence_score,
            "question_score": assessment.question_fit_score,
            "score_reason": assessment.reason,
        })
        accepted_sources.append(source)

    # Keep at most five best reviewed sources for each expanded query. New
    # evidence can therefore displace the lowest-scoring item after each pass.
    by_expanded_query = defaultdict(list)
    for source in accepted_sources:
        by_expanded_query[source.get("expanded_question", "")].append(source)
    retained_sources = []
    for candidates in by_expanded_query.values():
        candidates.sort(
            key=lambda item: (
                item.get("evidence_score", 0) + item.get("question_score", 0),
                item.get("evidence_score", 0),
            ),
            reverse=True,
        )
        retained_sources.extend(candidates[:5])

    questions_by_query = {item["query"]: item for item in expanded_questions}
    question_reviews = []
    targeted_queries = []
    all_questions_meet_threshold = bool(expanded_questions)
    reviewed_queries = set()
    for assessment in review.questions:
        parent = questions_by_query.get(assessment.expanded_question)
        if parent is None:
            parent = next((item for item in expanded_questions
                           if item["research_question"] == assessment.research_question), None)
        if parent is None:
            continue
        has_accepted_evidence = any(
            source.get("expanded_question") == (parent.get("base_query") or parent["query"])
            for source in retained_sources
        )
        coverage_score = assessment.evidence_coverage_score
        question_score = assessment.question_fit_score
        if not has_accepted_evidence:
            coverage_score = min(coverage_score, 2)
            question_score = min(question_score, 2)
        normalized = {
            "expanded_question": assessment.expanded_question,
            "research_question": assessment.research_question,
            "coverage_score": coverage_score,
            "question_score": question_score,
            "missing_aspects": assessment.missing_aspects,
            "targeted_queries": assessment.targeted_queries,
        }
        question_reviews.append(normalized)
        reviewed_queries.add(parent["query"])
        if coverage_score < 3 or question_score < 3:
            all_questions_meet_threshold = False
            requested_queries = assessment.targeted_queries or [
                f"{parent['query']} {aspect} 权威数据 研究证据"
                for aspect in (assessment.missing_aspects or [parent["coverage_aspect"]])
            ]
            for query in requested_queries:
                if query.strip():
                    targeted_queries.append({
                        "research_question": assessment.research_question,
                        "query": query.strip(),
                        "coverage_aspect": "; ".join(assessment.missing_aspects),
                        "base_query": parent.get("base_query") or parent["query"],
                    })

    for question in expanded_questions:
        if question["query"] not in reviewed_queries:
            all_questions_meet_threshold = False
            question_reviews.append({
                "expanded_question": question["query"],
                "research_question": question["research_question"],
                "coverage_score": 1,
                "question_score": 1,
                "missing_aspects": [question["coverage_aspect"]],
                "targeted_queries": [],
            })
            targeted_queries.append({
                "research_question": question["research_question"],
                "query": f"{question['query']} authoritative evidence data",
                "coverage_aspect": question["coverage_aspect"],
                "base_query": question.get("base_query") or question["query"],
            })

    deduplicated_queries = []
    seen_queries = set()
    per_base_query = defaultdict(int)
    for item in targeted_queries:
        key = (item["base_query"], item["query"].casefold())
        if key in seen_queries or per_base_query[item["base_query"]] >= 2:
            continue
        seen_queries.add(key)
        per_base_query[item["base_query"]] += 1
        deduplicated_queries.append(item)
    targeted_queries = deduplicated_queries[:MAX_TARGETED_QUERIES_PER_ROUND]

    needs_search = (
        not all_questions_meet_threshold
        and round_number < int(state.get("max_search_rounds", MAX_SEARCH_ROUNDS))
        and bool(targeted_queries)
    )
    save_graph_checkpoint(state["task_id"], {
        "sources": retained_sources,
        "coverage_reviews": question_reviews,
        "pending_search_queries": targeted_queries if needs_search else [],
        "coverage_needs_search": needs_search,
        "search_round_active": False,
    })
    emit_node_event(
        "review_evidence", "completed", round=round_number,
        source_count=len(retained_sources), question_reviews=question_reviews,
        coverage_sufficient=all_questions_meet_threshold,
        continuing_search=needs_search,
    )
    logger.info("evidence review completed round=%d sources=%d continue=%s",
                round_number, len(retained_sources), needs_search)
    return {
        "sources": retained_sources,
        "coverage_reviews": question_reviews,
        "pending_search_queries": targeted_queries if needs_search else [],
        "coverage_needs_search": needs_search,
        "search_round_active": False,
    }
