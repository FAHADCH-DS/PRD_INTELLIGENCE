import argparse
import json
import sys
from pathlib import Path

from .pdf_io import generate_prd_pdf, read_prd_file
from .workflow import HumanClarificationRequired, build_pipeline


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Analyze, improve, and validate a product requirements document."
    )
    parser.add_argument(
        "input",
        type=Path,
        help="Path to a text or text-based PDF requirements document",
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

    input_path = args.input.resolve()
    output_path = (
        args.output or input_path.with_name(f"{input_path.stem}.improved.pdf")
    ).resolve()
    report_path = (args.report or output_path.with_suffix(".report.json")).resolve()
    if input_path in (output_path, report_path):
        parser.error("Output and report paths must not overwrite the input PRD.")
    if output_path == report_path:
        parser.error("The PRD output and JSON report must use different paths.")

    try:
        prd = read_prd_file(input_path)
        pipeline = build_pipeline()
        answers: list[dict[str, str]] = []
        for _ in range(3):
            try:
                result = pipeline.invoke(
                    {"original_prd": prd, "clarification_answers": answers}
                )
                break
            except HumanClarificationRequired as exc:
                print("\nStakeholder clarification is required:")
                if not sys.stdin.isatty():
                    questions = "\n".join(f"- {question}" for question in exc.questions)
                    raise RuntimeError(
                        "Cannot answer clarification questions in non-interactive "
                        f"mode:\n{questions}"
                    ) from exc
                for question in exc.questions:
                    answer = input(f"\n{question}\nAnswer: ").strip()
                    answers.append({"question": question, "answer": answer})
        else:
            raise RuntimeError(
                "The Analyst still needs clarification after three attempts."
            )

        engineering = result["engineer_output"]
        validation = result["validator_result"]
        report = {
            "analyst_report": result["analyst_report"].model_dump(mode="json"),
            "engineering_output": engineering.model_dump(mode="json"),
            "validation_result": validation.model_dump(mode="json"),
            "rounds": result["round"],
            "human_escalation": result.get("human_escalation", []),
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        if output_path.suffix.lower() == ".pdf":
            output_path.write_bytes(
                generate_prd_pdf(
                    engineering.final_prd,
                    validation_score=validation.score,
                    validation_passed=validation.passed,
                    human_escalation=result.get("human_escalation", []),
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
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"prd-intelligence: error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    print(f"Improved PRD: {output_path}")
    print(f"Analysis report: {report_path}")
    print(f"Validation score: {validation.score:g}/100")
    if result.get("human_escalation"):
        print("Human review is required:")
        for item in result["human_escalation"]:
            print(f"- {item}")
        raise SystemExit(1)
    print("Validation passed.")
