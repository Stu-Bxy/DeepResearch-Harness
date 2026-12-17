import logging
from datetime import datetime, timezone

from core.config import llm
from core.episodic_memory import retrieve_episodes
from core.events import emit_node_event
from core.memory import MAX_WORKING_MEMORY_TOKENS
from core.token_count import count_tokens, truncate_to_tokens
from db.repository import save_graph_checkpoint
from research.state import ResearchPlan, ResearchState

logger = logging.getLogger(__name__)
planner_llm = llm.with_structured_output(
    ResearchPlan, method="function_calling"
)
WORKING_MEMORY_QUESTION_LIMIT = 4
EPISODIC_MEMORY_TOP_K = 3
EPISODIC_MEMORY_TOKEN_BUDGET = 1800


def plan_research(state: ResearchState) -> dict:
    logger.info("node=plan_research status=started topic=%r", state["topic"])
    emit_node_event("plan_research", "started")
    saved_questions = state.get("research_questions", [])
    if saved_questions:
        emit_node_event(
            "plan_research", "completed", question_count=len(saved_questions),
            questions=saved_questions,
        )
        return {"research_questions": saved_questions}
    working_memory = state.get("working_memory", {})
    user_questions = working_memory.get("user_questions", [])
    recent_questions = user_questions[-WORKING_MEMORY_QUESTION_LIMIT:]
    recent_messages = working_memory.get("recent_messages", [])
    as_of = state.get("as_of") or datetime.now(timezone.utc).isoformat()
    episodic_memories = []
    if state.get("session_id"):
        try:
            episodic_memories = retrieve_episodes(
                query=state["topic"],
                user_id=state["user_id"],
                session_id=state["session_id"],
                as_of=as_of,
                top_k=EPISODIC_MEMORY_TOP_K,
                half_life_days=30,
            )
        except Exception:
            logger.exception("episodic memory retrieval failed task_id=%s", state["task_id"])
    save_graph_checkpoint(
        state["task_id"],
        {"episodic_memories": episodic_memories, "as_of": as_of},
    )
    history_text = "\n".join(f"- {question}" for question in recent_questions) or "（无）"
    dialogue_text = "\n".join(
        f"助手：{message['content']}" for message in recent_messages
    ) or "（无）"
    episodic_parts = []
    episodic_tokens = 0
    for episode in episodic_memories:
        remaining = EPISODIC_MEMORY_TOKEN_BUDGET - episodic_tokens
        if remaining <= 0:
            break
        excerpt = truncate_to_tokens(
            f"过往问题：{episode['question']}\n过往研究摘要：{episode['answer']}",
            remaining,
        )
        used_tokens = count_tokens(excerpt)
        if used_tokens:
            episodic_parts.append(excerpt)
            episodic_tokens += used_tokens
    episodic_text = "\n\n".join(episodic_parts) or "（无相关历史研究）"
    try:
        plan = planner_llm.invoke(
            f"""
你是一名深度研究规划助手。请围绕给定研究主题，制定一组用于组织最终报告的核心研究问题。

要求：
1. 根据原问题包含的小问题数量，输出 2 到 4 个研究问题，主要是对原问题的拆分。
2. 每个问题应回答主题中一个重要且彼此不同的方面；问题之间不得重复、包含或仅改变措辞。
3. 问题应具体、可验证，并适合基于公开网络资料回答。
4. 优先覆盖：定义或背景、政策或规则、现状与数据、机制或影响、案例或比较、挑战与趋势；只选择与当前主题真正相关的方面，不必机械覆盖全部类别。
5. 若主题包含明确的地区、对象、时间范围或比较对象，问题必须保留这些限定条件。
6. 不要生成搜索关键词、搜索式、资料来源建议、回答结论或细分子问题。
7. 使用与用户主题一致的语言表达。

当前会话工作记忆保留的最近用户问题（最多 {MAX_WORKING_MEMORY_TOKENS} tokens）：
{history_text}

当前会话最近对话：
{dialogue_text}

从历史研究中检索到的相关情景记忆（检索参考时间：{as_of}）：
{episodic_text}

研究主题：{state["topic"]}
"""
        )
    except Exception:
        logger.exception("node=plan_research status=failed topic=%r", state["topic"])
        emit_node_event("plan_research", "failed")
        raise

    logger.info(
        "node=plan_research status=completed topic=%r question_count=%d",
        state["topic"], len(plan.questions),
    )
    save_graph_checkpoint(
        state["task_id"], {"research_questions": plan.questions}
    )
    emit_node_event(
        "plan_research", "completed", question_count=len(plan.questions),
        questions=plan.questions,
    )
    return {"research_questions": plan.questions}
