import base64
import io

import pytest
from prd_intelligence.models import (
    AnalystReport,
    EngineeringOutput,
    ValidationResult,
)
from prd_intelligence.pdf_io import extract_prd_text, generate_prd_pdf, read_prd_file
from prd_intelligence.web import analyze_pdf, parse_pdf_upload
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas


def make_pdf(text: str | None) -> bytes:
    buffer = io.BytesIO()
    canvas = Canvas(buffer)
    if text:
        canvas.drawString(72, 720, text)
    canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def test_extract_text_from_pdf_and_read_pdf_path(tmp_path):
    source_pdf = make_pdf("The system shall preserve approved project details.")
    path = tmp_path / "source.pdf"
    path.write_bytes(source_pdf)

    assert "preserve approved project details" in extract_prd_text(source_pdf)
    assert "preserve approved project details" in read_prd_file(path)


def test_reject_invalid_or_scanned_pdf():
    with pytest.raises(ValueError, match="not a valid PDF"):
        extract_prd_text(b"not a pdf")
    with pytest.raises(ValueError, match="OCR"):
        extract_prd_text(make_pdf(None))


def test_generate_searchable_clean_pdf_from_markdown_with_validation_notice():
    generated = generate_prd_pdf(
        "# Requirements\n\nA **signed-in user** can create a task.\n\n"
        "- Preserve stakeholder-approved details.\n"
        "- Mark unresolved items as [TBC - stakeholder].",
        validation_score=75,
        validation_passed=False,
        human_escalation=["Confirm the approved title length."],
    )
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(generated)).pages
    )

    assert generated.startswith(b"%PDF-")
    assert "Requirements" in extracted
    assert "signed-in user" in extracted
    assert "TBC - stakeholder" in extracted
    assert "HUMAN REVIEW REQUIRED" in extracted
    assert "Confirm the approved title length" in extracted


def test_pdf_upload_parser_extracts_pdf_and_answers():
    source_pdf = make_pdf("Original requirements.")
    boundary = "test-boundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="source.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + source_pdf
        + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="answers"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            '[{"question":"Which roles?","answer":"Admins and users."}]\r\n'
            f"--{boundary}--\r\n"
        ).encode()
    )

    filename, content, answers = parse_pdf_upload(
        f"multipart/form-data; boundary={boundary}", body
    )

    assert filename == "source.pdf"
    assert content == source_pdf
    assert answers == [{"question": "Which roles?", "answer": "Admins and users."}]


def test_web_analysis_returns_pdf_and_report(monkeypatch):
    source_pdf = make_pdf("Original requirements.")

    class FakePipeline:
        def invoke(self, state):
            assert "Original requirements." in state["original_prd"]
            assert state["continue_on_clarifications"] is True
            return {
                "analyst_report": AnalystReport(issues=[]),
                "engineer_output": EngineeringOutput(
                    final_prd="# Improved PRD\n\nRequirement from source.",
                    requirements=[],
                ),
                "validator_result": ValidationResult(passed=True, score=90),
                "round": 1,
                "human_escalation": [],
            }

    monkeypatch.setattr("prd_intelligence.web.build_pipeline", FakePipeline)
    result = analyze_pdf(source_pdf, [])
    output_pdf = base64.b64decode(result["improved_pdf_base64"])

    assert result["status"] == "complete"
    assert result["validation_result"]["passed"]
    assert result["requires_human_review"] is False
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )
    assert "Improved PRD" in extracted
    assert "90/100" in extracted
