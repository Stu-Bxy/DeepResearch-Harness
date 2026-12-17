import logging
import os
import time
from hashlib import sha256
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from ddgs import DDGS
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from core.config import llm
from core.events import emit_node_event
from db.repository import save_graph_checkpoint
from research.state import ResearchSource, ResearchState, ResearchSubquestion

logger = logging.getLogger(__name__)
MAX_RESULTS_PER_EXPANDED_QUESTION = 5
# The evaluation baseline uses at most four expanded queries per research
# question. Keep the setting bounded at that baseline so performance tuning
# can only preserve or reduce expansion work, never silently increase it.
MAX_EXPANDED_QUESTIONS_PER_RESEARCH_QUESTION = min(
    4, max(1, int(os.getenv("MAX_EXPANDED_QUESTIONS_PER_RESEARCH_QUESTION", "4")))
)
MAX_SEARCH_ROUNDS = 3
SEARCH_TIMEOUT_SECONDS = max(5, int(os.getenv("SEARCH_TIMEOUT_SECONDS", "20")))
SEARCH_RETRIES = max(0, int(os.getenv("SEARCH_RETRIES", "1")))
SEARCH_RETRY_BACKOFF_SECONDS = max(0.0, float(os.getenv("SEARCH_RETRY_BACKOFF_SECONDS", "1")))
SEARCH_FALLBACK_TIMEOUT_SECONDS = max(
    5, int(os.getenv("SEARCH_FALLBACK_TIMEOUT_SECONDS", "12"))
)
SEARCH_REGION = os.getenv("SEARCH_REGION", "wt-wt")
SEARCH_BACKEND = os.getenv("SEARCH_BACKEND", "yahoo")
SEARCH_FALLBACK_BACKENDS = tuple(
    backend.strip()
    for backend in os.getenv(
        "SEARCH_FALLBACK_BACKENDS", "auto,duckduckgo,brave"
    ).split(",")
    if backend.strip()
)


def search_results(query: str) -> list[dict]:
    """Search with bounded retry, then try independent DDGS providers."""
    backends = list(dict.fromkeys((SEARCH_BACKEND, *SEARCH_FALLBACK_BACKENDS)))
    last_error: DDGSException | None = None
    for backend_index, backend in enumerate(backends):
        timeout_seconds = (
            SEARCH_TIMEOUT_SECONDS if backend_index == 0
            else SEARCH_FALLBACK_TIMEOUT_SECONDS
        )
        retries = SEARCH_RETRIES if backend_index == 0 else 0
        for attempt in range(retries + 1):
            try:
                with DDGS(timeout=timeout_seconds) as client:
                    results = client.text(
                        query,
                        region=SEARCH_REGION,
                        safesearch="moderate",
                        # Do not silently restrict research to the last year.
                        timelimit=None,
                        max_results=MAX_RESULTS_PER_EXPANDED_QUESTION,
                        backend=backend,
                    )
                if results:
                    if backend_index:
                        logger.info(
                            "search fallback succeeded backend=%s result_count=%d query=%r",
                            backend, len(results), query,
                        )
                    return results
                last_error = DDGSException("backend returned no results")
            except TimeoutException as error:
                last_error = error
                if attempt < retries:
                    delay = SEARCH_RETRY_BACKOFF_SECONDS * (attempt + 1)
                    logger.warning(
                        "search timeout; retrying backend=%s attempt=%d/%d "
                        "timeout_seconds=%d error=%s query=%r",
                        backend,
                        attempt + 1,
                        retries,
                        timeout_seconds,
                        str(error)[:240],
                        query,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
            except RatelimitException as error:
                last_error = error
                logger.warning(
                    "search backend rate limited backend=%s error=%s query=%r",
                    backend, str(error)[:240], query,
                )
            except DDGSException as error:
                last_error = error
                logger.warning(
                    "search backend failed backend=%s error=%s query=%r",
                    backend, str(error)[:240], query,
                )
            break
    if last_error:
        raise last_error
    return []


class ExpandedQuestion(BaseModel):
    research_question: str
    query: str
    coverage_aspect: str


class ExpandedQuestionSet(BaseModel):
    subquestions: list[ExpandedQuestion]


expansion_llm = llm.with_structured_output(
    ExpandedQuestionSet, method="function_calling"
)


def expand_questions(state: ResearchState) -> list[ResearchSubquestion]:
    existing = state.get("expanded_questions") or []
    if existing:
        return existing
    plan = "\n".join(f"- {question}" for question in state["research_questions"])
    expanded = expansion_llm.invoke(
        f"""你是一名研究检索规划助手。下面给出研究主题及已经确定的核心研究问题。请不要改写、拆分、合并或新增这些核心研究问题；你的任务只是为每个问题设计可执行的检索 query，以寻找互补的公开证据。

要求：
1. 每个核心研究问题生成 2 到 3 条 query，目的是每个核心问题找到不同类型的证据。
2. 同一问题下的 query 必须互补，分别优先寻找不同证据类型或角度，例如：官方政策或原始文件、统计数据或数据库、学术研究或行业报告、具体案例或实施效果。不要生成同义改写的 query。
3. 每条 query 应尽量包含：研究对象或关键实体、地区或时间限制（如果题目已有）、以及所需证据类型或来源线索。
4. query 应简洁、可直接提交给搜索引擎；必要时可使用中文或英文，优先选择更可能找到权威一手资料的语言。
5. 不要虚构不存在的年份、机构、法规名称、统计数据或结论。
6. `coverage_aspect` 用简短文本说明这条 query 要补足的证据角度，例如“中国现行监管要求”“市场规模统计”“欧盟制度比较”“企业回收案例”。
7. 每一条输出的 `research_question` 必须与输入中的某一条核心研究问题逐字一致。
8. 不得遗漏任何核心研究问题，不得输出与研究主题无关的 query。


研究主题：{state['topic']}
研究问题：
{plan}
"""
    )
    output: list[ResearchSubquestion] = []
    for item in expanded.subquestions:
        if item.research_question not in state["research_questions"]:
            continue
        query = item.query.strip()
        if query:
            output.append({
                "research_question": item.research_question,
                "query": query,
                "coverage_aspect": item.coverage_aspect.strip(),
                "base_query": query,
            })
    per_parent = {}
    capped_output = []
    for item in output:
        parent = item["research_question"]
        if per_parent.get(parent, 0) >= MAX_EXPANDED_QUESTIONS_PER_RESEARCH_QUESTION:
            continue
        per_parent[parent] = per_parent.get(parent, 0) + 1
        capped_output.append(item)
    output = capped_output
    # A malformed expansion should not prevent a usable search from running.
    covered = {item["research_question"] for item in output}
    for question in state["research_questions"]:
        if question not in covered:
            output.append({"research_question": question, "query": question,
                           "coverage_aspect": question, "base_query": question})
    save_graph_checkpoint(state["task_id"], {"expanded_questions": output})
    return output


def normalize_source(
    item: dict, research_question: str, expanded_question: str, search_query: str,
) -> ResearchSource | None:
    url = item.get("link") or item.get("href") or item.get("url")
    if not isinstance(url, str):
        return None
    url = url.strip()
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in {"https", "http"} or not parsed_url.netloc:
        return None
    title = item.get("title")
    summary = item.get("snippet") or item.get("body") or item.get("description") or "搜索结果未提供摘要。"
    if not isinstance(summary, str) or not summary.strip():
        summary = "搜索结果未提供摘要。"
    if not isinstance(title, str) or not title.strip():
        title = url
    return {
        "source_id": sha256(f"{url}\0{expanded_question}".encode("utf-8")).hexdigest()[:20],
        "title": title.strip().replace("\r", " ").replace("\n", " "),
        "url": url,
        "summary": summary.strip(),
        "research_question": research_question,
        "expanded_question": expanded_question,
        "search_query": search_query,
        "evidence_score": None,
        "question_score": None,
        "score_reason": "",
        "published_at": str(item.get("date") or item.get("published") or "").strip() or None,
    }


def search_web(state: ResearchState) -> dict:
    expanded_questions = expand_questions(state)
    if state.get("search_round_active"):
        pending_queries = state.get("pending_search_queries", [])
    else:
        pending_queries = state.get("pending_search_queries") or expanded_questions

    round_number = int(state.get("search_round", 0))
    if not state.get("search_round_active"):
        round_number += 1
    logger.info("node=search_web status=started topic=%r round=%d query_count=%d",
                    state["topic"], round_number, len(pending_queries))
    emit_node_event("search_web", "started", round=round_number,
                    question_count=len(pending_queries))
    sources: list[ResearchSource] = list(state.get("sources", []))
    failed_searches = 0
    save_graph_checkpoint(state["task_id"], {
        "search_round": round_number,
        "search_round_active": True,
        "pending_search_queries": pending_queries,
    })
    for index, query_item in enumerate(pending_queries):
        query = query_item["query"]
        try:
            results = search_results(query[:240])
            for item in results[:MAX_RESULTS_PER_EXPANDED_QUESTION]:
                source = normalize_source(
                    item,
                    query_item["research_question"],
                    query_item.get("base_query") or query,
                    query,
                )
                if source and not any(
                    existing.get("url") == source["url"]
                    and existing.get("expanded_question") == source["expanded_question"]
                    for existing in sources
                ):
                    sources.append(source)
        except Exception as error:
            failed_searches += 1
            reason = f"{type(error).__name__}: {error}"[:300]
            logger.warning("search failed query=%r reason=%s", query, reason)
            emit_node_event("search_web", "search_failed", question=query,
                            reason=reason)
        save_graph_checkpoint(state["task_id"], {
            "sources": sources,
            "expanded_questions": expanded_questions,
            "pending_search_queries": pending_queries[index + 1:],
            "search_round": round_number,
            "search_round_active": True,
        })

    emit_node_event("search_web", "completed", round=round_number,
                    source_count=len(sources), failed_search_count=failed_searches)
    return {"sources": sources, "expanded_questions": expanded_questions,
            "pending_search_queries": [], "searched_queries": pending_queries,
            "search_round": round_number, "search_round_active": False}
