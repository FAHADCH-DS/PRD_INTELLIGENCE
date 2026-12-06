import io
import os
import re
from html import escape
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    ListFlowable,
    ListItem,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)

MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_CHARACTERS = 500_000
MAX_PDF_PAGES = 250


def extract_prd_text(pdf_bytes: bytes) -> str:
    if not pdf_bytes:
        raise ValueError("The uploaded PDF is empty.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("The PDF exceeds the 10 MB upload limit.")
    if b"%PDF-" not in pdf_bytes[:1024]:
        raise ValueError("The uploaded file is not a valid PDF.")

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes), strict=False)
        if reader.is_encrypted:
            raise ValueError("Password-protected PDFs are not supported.")
        if not reader.pages:
            raise ValueError("The PDF has no pages.")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError("The PDF exceeds the 250 page processing limit.")
        page_text = [page.extract_text() or "" for page in reader.pages]
    except ValueError:
        raise
    except (OSError, PyPdfError) as exc:
        raise ValueError(
            "Could not read the PDF. Check that the file is valid."
        ) from exc

    text = "\n\n".join(value.strip() for value in page_text if value.strip())
    pages_without_text = [
        str(index + 1) for index, value in enumerate(page_text) if not value.strip()
    ]
    if pages_without_text:
        raise ValueError(
            "No selectable text was found on PDF page(s) "
            f"{', '.join(pages_without_text)}. Scanned or image-only pages need OCR "
            "before the complete document can be analyzed."
        )
    if not text:
        raise ValueError(
            "No selectable text was found. Scanned or image-only PDFs need OCR "
            "before they can be analyzed."
        )
    if len(text) > MAX_EXTRACTED_CHARACTERS:
        raise ValueError(
            "The extracted PDF text exceeds the 500,000 character processing limit."
        )
    return text


def read_prd_file(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        return extract_prd_text(path.read_bytes())
    return path.read_text(encoding="utf-8")


def _register_fonts() -> tuple[str, str, str]:
    candidates = (
        (
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf",
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arialbd.ttf",
        ),
        (
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ),
    )
    for regular, bold in candidates:
        if regular.is_file() and bold.is_file():
            if "PRDUnicode" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("PRDUnicode", str(regular)))
                pdfmetrics.registerFont(TTFont("PRDUnicode-Bold", str(bold)))
                pdfmetrics.registerFontFamily(
                    "PRDUnicode",
                    normal="PRDUnicode",
                    bold="PRDUnicode-Bold",
                    italic="PRDUnicode",
                    boldItalic="PRDUnicode-Bold",
                )
            return "PRDUnicode", "PRDUnicode-Bold", "PRDUnicode"
    return "Helvetica", "Helvetica-Bold", "Courier"


def _paragraph_text(markdown: str, code_font: str) -> str:
    text = escape(markdown, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(
        r"`([^`]+)`",
        lambda match: f'<font name="{code_font}">{match.group(1)}</font>',
        text,
    )
    return text


def _markdown_story(
    markdown: str,
    body_font: str,
    bold_font: str,
    code_font: str,
    validation_score: float | None,
    validation_passed: bool | None,
    human_escalation: list[str],
):
    styles = getSampleStyleSheet()
    styles.add(
        ParagraphStyle(
            "PRDBody",
            parent=styles["BodyText"],
            fontName=body_font,
            fontSize=10,
            leading=14,
            spaceAfter=6,
            wordWrap="CJK",
        )
    )
    for level, size in ((1, 21), (2, 16), (3, 13)):
        styles.add(
            ParagraphStyle(
                f"PRDH{level}",
                parent=styles[f"Heading{level}"],
                fontName=bold_font,
                fontSize=size,
                leading=size + 4,
                textColor=colors.HexColor("#183153"),
                spaceBefore=12,
                spaceAfter=7,
                keepWithNext=True,
            )
        )

    story = []
    if validation_score is not None and validation_passed is not None:
        status = "PASSED" if validation_passed else "HUMAN REVIEW REQUIRED"
        notice_style = ParagraphStyle(
            "PRDValidationNotice",
            parent=styles["BodyText"],
            fontName=bold_font,
            fontSize=10,
            leading=14,
            textColor=colors.HexColor("#17663a" if validation_passed else "#8a3c16"),
            backColor=colors.HexColor("#e8f5ed" if validation_passed else "#fff2e8"),
            borderPadding=8,
            spaceAfter=12,
        )
        story.append(
            Paragraph(
                f"Validation: {status} — {validation_score:g}/100",
                notice_style,
            )
        )
        if human_escalation:
            story.append(
                Paragraph(
                    "Items requiring stakeholder review:",
                    styles["PRDBody"],
                )
            )
            story.append(
                ListFlowable(
                    [
                        ListItem(
                            Paragraph(escape(item, quote=False), styles["PRDBody"])
                        )
                        for item in human_escalation
                    ],
                    bulletType="bullet",
                    leftIndent=20,
                    bulletFontName=body_font,
                    bulletFontSize=9,
                )
            )
            story.append(Spacer(1, 10))

    paragraphs: list[str] = []
    list_items: list[tuple[str, bool]] = []

    def flush_paragraph():
        if paragraphs:
            story.append(
                Paragraph(
                    _paragraph_text(" ".join(paragraphs), code_font),
                    styles["PRDBody"],
                )
            )
            paragraphs.clear()

    def flush_list():
        if list_items:
            story.append(
                ListFlowable(
                    [
                        ListItem(
                            Paragraph(
                                _paragraph_text(text, code_font), styles["PRDBody"]
                            ),
                            bulletColor=colors.HexColor("#183153"),
                        )
                        for text, _ in list_items
                    ],
                    bulletType="1" if list_items[0][1] else "bullet",
                    start="1",
                    leftIndent=20,
                    bulletFontName=body_font,
                    bulletFontSize=9,
                )
            )
            story.append(Spacer(1, 4))
            list_items.clear()

    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line:
            flush_paragraph()
            flush_list()
            continue
        heading = re.match(r"^(#{1,3})\s+(.+)$", line)
        if heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            story.append(
                Paragraph(
                    _paragraph_text(heading.group(2), code_font),
                    styles[f"PRDH{level}"],
                )
            )
            continue
        item = re.match(r"^(?:[-*+]\s+|(\d+)[.)]\s+)(.+)$", line)
        if item:
            flush_paragraph()
            list_items.append((item.group(2), bool(item.group(1))))
            continue
        flush_list()
        paragraphs.append(line)

    flush_paragraph()
    flush_list()
    return story


def generate_prd_pdf(
    markdown: str,
    *,
    validation_score: float | None = None,
    validation_passed: bool | None = None,
    human_escalation: list[str] | None = None,
) -> bytes:
    if not markdown.strip():
        raise ValueError("Cannot create a PDF from an empty improved PRD.")

    body_font, bold_font, code_font = _register_fonts()

    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=52,
        leftMargin=52,
        topMargin=58,
        bottomMargin=48,
        title="Improved Product Requirements Document",
        author="PRD Intelligence",
    )
    story = _markdown_story(
        markdown,
        body_font,
        bold_font,
        code_font,
        validation_score,
        validation_passed,
        human_escalation or [],
    )

    def decorate_page(canvas, doc):
        canvas.saveState()
        canvas.setFont(body_font, 8)
        canvas.setFillColor(colors.HexColor("#667085"))
        canvas.drawString(52, 28, "Generated by PRD Intelligence")
        canvas.drawRightString(A4[0] - 52, 28, f"Page {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=decorate_page, onLaterPages=decorate_page)
    return buffer.getvalue()
