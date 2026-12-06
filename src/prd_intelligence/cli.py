import argparse
import json
import sys
from pathlib import Path

from .models import AnalystReport, ClarificationQuestion
from .pdf_io import (
    extract_pdf_document,
    generate_prd_pdf,
    ocr_review_warnings,
    pdf_extraction_report,
    read_prd_file,
)
from .storage import RunStore
from .workflow import (
    HumanClarificationRequired,
    build_pipeline,
    merge_clarification_answers,
)


def get_run_store() -> RunStore:
    return RunStore()


def _collect_clarifications(
    questions: list[ClarificationQuestion],
    state: dict[str, object],
    run_id: str,
    store: RunStore,
) -> dict[str, object]:
    if not sys.stdin.isatty():
        raise RuntimeError(
            "Stakeholder clarification is required to resolve an ambiguous "
            f"requirement. Run `prd-intelligence --resume {run_id}` interactively."
        )

    answers: list[dict[str, str | bool | None]] = []
    for question in questions:
        print(
            f"\n{question.question_id} "
            f"(Requirement {question.requirement_id})"
        )
        print(question.ambiguity_or_missing_information)
        print(f"Why needed: {question.why_needed}")
        if question.suggested_answer_options:
            print("Suggested options: " + "; ".join(question.suggested_answer_options))
        try:
            answer = input(f"{question.question}\nAnswer or type 'skip': ").strip()
        except EOFError as exc:
            raise RuntimeError(
                "No clarification response was received. Resume the saved run "
                f"interactively with `prd-intelligence --resume {run_id}`."
            ) from exc
        skipped = answer.lower() == "skip" or not answer
        answers.append(
            {
                "question_id": question.question_id,
                "answer": None if skipped else answer,
                "skipped": skipped,
            }
        )

    resumed_state = merge_clarification_answers(state, answers)
    store.save_checkpoint(
        run_id,
        resumed_state,
        next_stage=resumed_state["resume_at"],
        status="running",
    )
    return resumed_state


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Analyze, improve, and validate a product requirements document."
    )
    parser.add_argument(
        "input",
        type=Path,
        nargs="?",
        help="Path to a text file or text-based/scanned PDF requirements document",
    )
    parser.add_argument(
        "--resume",
        dest="resume_id",
        help="Resume an incomplete run using its saved run ID.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help=(
            "Path for the improved PDF or Markdown PRD (default: <input>.improved.pdf)."
        ),
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="Path for the JSON analysis report (default: next to the output).",
    )
    args = parser.parse_args(argv)

    if args.resume_id and args.input:
        parser.error("Do not provide an input file when resuming a saved run.")
    if not args.resume_id and not args.input:
        parser.error("Provide an input file or use --resume RUN_ID.")

    input_path = args.input.resolve() if args.input else None
    store = get_run_store()
    run_id = args.resume_id
    extraction_report = None
    try:
        if run_id:
            saved_run = store.get_run(run_id)
            if saved_run is None:
                raise RuntimeError(f"Saved PRD run not found: {run_id}")
            print(f"Run ID: {run_id}")
            if saved_run.status == "completed":
                raise RuntimeError(f"PRD run {run_id} is already complete.")
            state = dict(saved_run.state)
            state["resume_at"] = saved_run.next_stage
            state.setdefault("clarification_answers", [])
            state["continue_on_clarifications"] = bool(
                state["clarification_answers"]
            )
            extraction_report = state.get("source_extraction")
            source_filename = saved_run.source_filename
            if saved_run.status == "awaiting_clarification":
                analyst_report = state.get("analyst_report")
                if not isinstance(analyst_report, AnalystReport):
                    raise RuntimeError(
                        "Saved run has no Analyst clarification state."
                    )
                state = _collect_clarifications(
                    analyst_report.clarification_questions,
                    state,
                    run_id,
                    store,
                )
        else:
            if input_path is None:
                raise RuntimeError("An input PRD path is required.")
            extraction = None
            if input_path.suffix.lower() == ".pdf":
                extraction = extract_pdf_document(input_path.read_bytes())
                prd = extraction.text
                ocr_warnings = ocr_review_warnings(extraction)
                extraction_report = pdf_extraction_report(extraction, ocr_warnings)
            else:
                prd = read_prd_file(input_path)
            source_filename = input_path.name
            state = {
                "original_prd": prd,
                "source_filename": source_filename,
                "source_extraction": extraction_report,
                "clarification_answers": [],
                "continue_on_clarifications": False,
            }

        if input_path:
            default_output = input_path.with_name(f"{input_path.stem}.improved.pdf")
        else:
            default_output = Path.cwd() / f"{Path(source_filename).stem}.improved.pdf"
        output_path = (args.output or default_output).resolve()
        report_path = (args.report or output_path.with_suffix(".report.json")).resolve()
        if input_path and input_path in (output_path, report_path):
            parser.error("Output and report paths must not overwrite the input PRD.")
        if output_path == report_path:
            parser.error("The PRD output and JSON report must use different paths.")

        if run_id is None:
            run_id = store.create_run(source_filename, state)
            state["run_id"] = run_id
            store.save_checkpoint(run_id, state, next_stage="chunk")
            print(f"Run ID: {run_id}")

        if state.get("resume_at") == "done":
            result = state
        else:
            pipeline = build_pipeline(store)
            while True:
                try:
                    result = pipeline.invoke(state)
                    break
                except HumanClarificationRequired as exc:
                    saved_run = store.get_run(run_id)
                    if saved_run is None:
                        raise RuntimeError(
                            f"Saved PRD run not found: {run_id}"
                        ) from exc
                    state = _collect_clarifications(
                        exc.questions,
                        dict(saved_run.state),
                        run_id,
                        store,
                    )

        engineering = result["engineer_output"]
        validation = result["validator_result"]
        human_escalation = list(result.get("human_escalation", []))
        extraction_report = result.get("source_extraction", extraction_report)
        source_extraction = (
            extraction_report if isinstance(extraction_report, dict) else None
        )
        if source_extraction:
            human_escalation.extend(source_extraction.get("warnings", []))
        report = {
            "run_id": run_id,
            "source_filename": source_filename,
            "source_extraction": source_extraction,
            "analyst_report": result["analyst_report"].model_dump(mode="json"),
            "engineering_output": engineering.model_dump(mode="json"),
            "validation_result": validation.model_dump(mode="json"),
            "rounds": result["round"],
            "clarification_answers": result.get("clarification_answers", []),
            "human_escalation": list(dict.fromkeys(human_escalation)),
            "requires_human_review": not validation.passed or bool(human_escalation),
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        if output_path.suffix.lower() == ".pdf":
            output_path.write_bytes(
                generate_prd_pdf(
                    engineering.final_prd,
                    validation_score=validation.score,
                    validation_passed=validation.passed and not human_escalation,
                    human_escalation=human_escalation,
                    ocr_pages=source_extraction.get("ocr_pages", [])
                    if source_extraction
                    else [],
                )
            )
        elif output_path.suffix.lower() in {".md", ".txt"}:
            output_path.write_text(engineering.final_prd, encoding="utf-8")
        else:
            raise ValueError("The improved PRD output must end in .pdf, .md, or .txt.")
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        store.save_report(run_id, report)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"prd-intelligence: error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    print(f"Improved PRD: {output_path}")
    print(f"Analysis report: {report_path}")
    print(f"Validation score: {validation.score:g}/100")
    if human_escalation:
        print("Human review is required:")
        for item in human_escalation:
            print(f"- {item}")
        raise SystemExit(1)
    print("Validation passed.")
