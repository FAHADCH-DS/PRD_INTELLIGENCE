from importlib.resources import files
from typing import TypedDict

from langgraph.graph import END, StateGraph

from .llm import invoke_structured
from .models import AnalystReport, EngineeringOutput, ValidationResult
from .rubric import PASS_THRESHOLD


class PipelineState(TypedDict, total=False):
    original_prd: str
    chunks: list[str]
    analyst_report: AnalystReport
    engineer_output: EngineeringOutput
    validator_result: ValidationResult
    round: int
    human_escalation: list[str]
    clarification_answers: list[dict[str, str]]
    continue_on_clarifications: bool


def chunk_prd(prd: str, max_chars: int = 8_000) -> list[str]:
    if max_chars <= 0:
        raise ValueError("max_chars must be greater than zero.")
    if len(prd) <= max_chars:
        return [prd]

    chunks: list[str] = []
    start = 0
    while start < len(prd):
        end = min(start + max_chars, len(prd))
        if end < len(prd):
            boundary = prd.rfind("\n", start, end)
            if boundary >= start:
                end = boundary + 1
        chunks.append(prd[start:end])
        start = end
    return chunks


class HumanClarificationRequired(RuntimeError):
    def __init__(self, questions: list[str]):
        super().__init__("Human clarification is required")
        self.questions = questions


def _prompt(name: str) -> str:
    return (
        files("prd_intelligence").joinpath("prompts", name).read_text(encoding="utf-8")
    )


def analyst_node(state: PipelineState) -> PipelineState:
    chunks = state.get("chunks") or chunk_prd(state["original_prd"])
    answers = state.get("clarification_answers", [])
    chunk_reports: list[AnalystReport] = []
    start_line = 1
    for index, chunk in enumerate(chunks, start=1):
        report = invoke_structured(
            _prompt("analyst.md"),
            {
                "original_prd_excerpt": chunk,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "source_start_line": start_line,
                "stakeholder_clarifications": answers,
            },
            AnalystReport,
        )
        chunk_reports.append(report)
        start_line += chunk.count("\n")

    merged = AnalystReport(
        issues=[issue for report in chunk_reports for issue in report.issues],
        missing_sections=list(
            dict.fromkeys(
                section
                for report in chunk_reports
                for section in report.missing_sections
            )
        ),
        clarification_questions=list(
            dict.fromkeys(
                question
                for report in chunk_reports
                for question in report.clarification_questions
            )
        ),
        vague_terms=list(
            dict.fromkeys(
                term for report in chunk_reports for term in report.vague_terms
            )
        ),
    )
    return {**state, "chunks": chunks, "analyst_report": merged}


def clarification_gate(state: PipelineState) -> PipelineState:
    questions = state.get(
        "analyst_report", AnalystReport(issues=[])
    ).clarification_questions
    if questions:
        if state.get("continue_on_clarifications", False):
            return state
        raise HumanClarificationRequired(questions)
    return state


def engineer_node(state: PipelineState) -> PipelineState:
    output = invoke_structured(
        _prompt("engineer.md"),
        {
            "original_prd": state["original_prd"],
            "analyst_report": state["analyst_report"].model_dump(mode="json"),
            "stakeholder_clarifications": state.get("clarification_answers", []),
            "previous_final_prd": (
                state["engineer_output"].final_prd
                if "engineer_output" in state
                else None
            ),
            "previous_validation": (
                state["validator_result"].model_dump(mode="json")
                if "validator_result" in state
                else None
            ),
        },
        EngineeringOutput,
    )
    return {**state, "engineer_output": output}


def validator_node(state: PipelineState) -> PipelineState:
    result = invoke_structured(
        _prompt("validator.md"),
        {
            "original_prd": state["original_prd"],
            "analyst_report": state["analyst_report"].model_dump(mode="json"),
            "final_prd": state["engineer_output"].final_prd,
        },
        ValidationResult,
    )
    return {**state, "round": state.get("round", 0) + 1, "validator_result": result}


def route_after_validation(state: PipelineState) -> str:
    result = state["validator_result"]
    questions = state["analyst_report"].clarification_questions
    if state.get("continue_on_clarifications", False) and questions:
        return "human"
    unresolved = result.unresolved_tbcs or result.unsupported_assumptions
    if unresolved:
        return "human"
    if result.passed and result.score >= PASS_THRESHOLD:
        return "end"
    if state.get("round", 0) >= 3:
        return "human"
    return "engineer"


def human_escalation_node(state: PipelineState) -> PipelineState:
    result = state["validator_result"]
    items = result.unresolved_tbcs + result.unsupported_assumptions
    if state.get("continue_on_clarifications", False):
        items.extend(state["analyst_report"].clarification_questions)
    if not items:
        items = [
            (
                f"Validation did not pass after {state.get('round', 0)} rounds "
                f"(score: {result.score:g}/100)."
            )
        ]
    return {**state, "human_escalation": list(dict.fromkeys(items))}


def build_pipeline():
    graph = StateGraph(PipelineState)
    graph.add_node(
        "chunk",
        lambda state: {**state, "chunks": chunk_prd(state["original_prd"])},
    )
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
    graph.add_conditional_edges(
        "validator",
        route_after_validation,
        {"engineer": "engineer", "human": "human", "end": END},
    )
    graph.add_edge("human", END)
    return graph.compile()
