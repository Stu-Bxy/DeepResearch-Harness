from typing import Literal, TypedDict

from pydantic import BaseModel


class ConversationMessage(TypedDict):
    role: Literal["user", "assistant"]
    content: str


class WorkingMemory(TypedDict):
    user_questions: list[str]
    recent_messages: list[ConversationMessage]


class ResearchSource(TypedDict):
    source_id: str
    title: str
    url: str
    summary: str
    research_question: str
    expanded_question: str
    search_query: str
    evidence_score: int | None
    question_score: int | None
    score_reason: str
    published_at: str | None


class ResearchSubquestion(TypedDict):
    research_question: str
    query: str
    coverage_aspect: str
    base_query: str


class ResearchState(TypedDict):
    research_questions: list[str]
    sources: list[ResearchSource]
    completed_search_questions: list[str]
    expanded_questions: list[ResearchSubquestion]
    pending_search_queries: list[ResearchSubquestion]
    coverage_reviews: list[dict]
    search_round: int
    search_round_active: bool
    max_search_rounds: int
    coverage_needs_search: bool
    topic: str
    report: str
    task_id: str
    resume_from: str
    awaiting_confirmation: bool
    session_id: str
    user_id: str
    created_at: str
    working_memory: WorkingMemory
    episodic_memories: list[dict]
    as_of: str


class ResearchPlan(BaseModel):
    questions: list[str]
