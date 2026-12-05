from typing import TypedDict

from langgraph.graph import END, StateGraph

from .rubric import PASS_THRESHOLD, calculate_score


class PipelineState(TypedDict, total=False):
    original_prd: str
    chunks: list[str]
    analyst_report: dict
    engineer_output: dict
    validator_result: dict
    round: int
    human_escalation: list[str]


def chunk_prd(prd: str, max_chars: int = 8_000) -> list[str]:
    if len(prd) <= max_chars:
        return [prd]

    chunks: list[str] = []
    start = 0
    while start < len(prd):
        end = min(start + max_chars, len(prd))
        if end < len(prd):
            boundary = prd.rfind("\n", start, end)
            if boundary > start:
                end = boundary
        chunks.append(prd[start:end].strip())
        start = end
    return [chunk for chunk in chunks if chunk]


def analyst_node(state: PipelineState) -> PipelineState:
    raise NotImplementedError("Connect the Analyst prompt to an LLM provider.")


def clarification_gate(state: PipelineState) -> PipelineState:
    report = state.get("analyst_report", {})
    questions = report.get("clarification_questions", [])
    if questions:
        raise HumanClarificationRequired(questions)
    return state


class HumanClarificationRequired(RuntimeError):
    def __init__(self, questions: list[str]):
        super().__init__("Human clarification is required")
        self.questions = questions


def engineer_node(state: PipelineState) -> PipelineState:
    raise NotImplementedError("Connect the Engineer prompt to an LLM provider.")


def validator_node(state: PipelineState) -> PipelineState:
    issues = state.get("analyst_report", {}).get("issues", [])
    issue_types = [issue.get("issue_type") for issue in issues if isinstance(issue, dict)]
    score = calculate_score(issue_types)
    passed = score >= PASS_THRESHOLD
    return {
        **state,
        "round": state.get("round", 0) + 1,
        "validator_result": {
            "passed": passed,
            "score": score,
            "issue_ids": [issue.get("requirement_id") for issue in issues if issue.get("requirement_id")],
            "unsupported_assumptions": [],
            "unresolved_tbcs": state.get("engineer_output", {}).get("unresolved_tbcs", []),
        },
    }


def route_after_validation(state: PipelineState) -> str:
    result = state.get("validator_result", {})
    unresolved = result.get("unresolved_tbcs", []) or result.get("unsupported_assumptions", [])
    if unresolved:
        return "human"
    if result.get("passed"):
        return "end"
    if state.get("round", 0) >= 3:
        return "human"
    return "engineer"


def human_escalation_node(state: PipelineState) -> PipelineState:
    result = state.get("validator_result", {})
    items = result.get("unresolved_tbcs", []) + result.get("unsupported_assumptions", [])
    return {**state, "human_escalation": list(dict.fromkeys(items))}


def build_pipeline():
    graph = StateGraph(PipelineState)
    graph.add_node("chunk", lambda state: {**state, "chunks": chunk_prd(state["original_prd"])})
    graph.add_node("analyst", analyst_node)
    graph.add_node("clarification", clarification_gate)
    graph.add_node("engineer", engineer_node)
    graph.add_node("validator", validator_node)
    graph.add_node("human", human_escalation_node)
    graph.set_entry_point("chunk")
    graph.add_edge("chunk", "analyst")
    graph.add_edge("analyst", "clarification")
    graph.add_edge("clarification", "engineer")
    graph.add_edge("engineer", "validator")
    graph.add_conditional_edges("validator", route_after_validation, {"engineer": "engineer", "human": "human", "end": END})
    graph.add_edge("human", END)
    return graph.compile()
