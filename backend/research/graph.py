from langgraph.graph import END, START, StateGraph

from research.nodes.plan import plan_research
from research.nodes.review_evidence import review_evidence
from research.nodes.search import search_web
from research.nodes.write_report import write_report
from research.state import ResearchState

builder = StateGraph(ResearchState)
builder.add_node("plan_research", plan_research)
builder.add_node("write_report", write_report)
builder.add_node("search_web", search_web)
builder.add_node("review_evidence", review_evidence)


def select_entry_node(state: ResearchState) -> str:
    return state.get("resume_from") or "plan_research"


builder.add_conditional_edges(
    START,
    select_entry_node,
    {
        "plan_research": "plan_research",
        "search_web": "search_web",
        "review_evidence": "review_evidence",
        "write_report": "write_report",
    },
)
def select_after_plan(state: ResearchState) -> str:
    return END if state.get("awaiting_confirmation", False) else "search_web"


builder.add_conditional_edges(
    "plan_research",
    select_after_plan,
    {END: END, "search_web": "search_web"},
)
builder.add_edge("search_web", "review_evidence")


def select_after_review(state: ResearchState) -> str:
    return "search_web" if state.get("coverage_needs_search", False) else "write_report"


builder.add_conditional_edges(
    "review_evidence",
    select_after_review,
    {"search_web": "search_web", "write_report": "write_report"},
)
builder.add_edge("write_report", END)

research_graph = builder.compile()
