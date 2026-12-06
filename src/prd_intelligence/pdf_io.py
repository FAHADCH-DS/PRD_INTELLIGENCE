import io
import os
import re
from dataclasses import dataclass
from html import escape
from pathlib import Path
from threading import Lock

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
    LongTable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    TableStyle,
)

MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_CHARACTERS = 500_000
MAX_PDF_PAGES = 250
OCR_MIN_PAGE_TEXT_CHARACTERS = 80
OCR_RENDER_SCALE = 4
OCR_REVIEW_CONFIDENCE = 0.6

_PDFIUM_LOCK = Lock()


@dataclass(frozen=True)
class PdfExtraction:
    text: str
    page_count: int
    ocr_pages: list[int]
    ocr_confidence_by_page: dict[int, float]
    unreadable_pages: list[int]


def ocr_review_warnings(extraction: PdfExtraction) -> list[str]:
    warnings: list[str] = []
    if extraction.ocr_pages:
        pages = ", ".join(map(str, extraction.ocr_pages))
        warnings.append(
            f"Local OCR was used on source page(s) {pages}; verify the extracted "
            "wording against the original PDF."
        )
    low_confidence_pages = [
        page
        for page, confidence in extraction.ocr_confidence_by_page.items()
        if confidence < OCR_REVIEW_CONFIDENCE
    ]
    if low_confidence_pages:
        pages = ", ".join(map(str, low_confidence_pages))
        warnings.append(
            f"OCR confidence was low on source page(s) {pages}; manual review is "
            "required."
        )
    if extraction.unreadable_pages:
        pages = ", ".join(map(str, extraction.unreadable_pages))
        warnings.append(
            f"No text could be read from source page(s) {pages}; confirm they are "
            "blank or provide clearer scans."
        )
    return warnings


def pdf_extraction_report(
    extraction: PdfExtraction, warnings: list[str] | None = None
) -> dict:
    return {
        "page_count": extraction.page_count,
        "ocr_used": bool(extraction.ocr_pages),
        "ocr_pages": extraction.ocr_pages,
        "ocr_confidence_by_page": extraction.ocr_confidence_by_page,
        "unreadable_pages": extraction.unreadable_pages,
        "warnings": warnings if warnings is not None else ocr_review_warnings(extraction),
    }


def _recognize_page(document, page_index: int, ocr_engine) -> tuple[str, float | None]:
    try:
        with _PDFIUM_LOCK:
            page = document.get_page(page_index)
            try:
                bitmap = page.render(scale=OCR_RENDER_SCALE)
                try:
                    image = bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                page.close()
        result = ocr_engine(image)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(
            f"Local OCR failed on PDF page {page_index + 1}: {exc}"
        ) from exc

    if result is None or not result.txts:
        return "", None

    text_lines = [
        text.strip() for text in result.txts if isinstance(text, str) and text.strip()
    ]
    scores = [
        float(score)
        for text, score in zip(result.txts, result.scores)
        if isinstance(text, str) and text.strip() and score is not None
    ]
    confidence = sum(scores) / len(scores) if scores else None
    return "\n".join(text_lines), confidence


def extract_pdf_document(pdf_bytes: bytes) -> PdfExtraction:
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
        page_has_images = [
            bool(page.images)
            if len(text.strip()) < OCR_MIN_PAGE_TEXT_CHARACTERS
            else False
            for page, text in zip(reader.pages, page_text)
        ]
    except ValueError:
        raise
    except (OSError, PyPdfError) as exc:
        raise ValueError(
            "Could not read the PDF. Check that the file is valid."
        ) from exc

    ocr_page_indexes = [
        index
        for index, value in enumerate(page_text)
        if not value.strip()
        or (
            page_has_images[index]
            and len(value.strip()) < OCR_MIN_PAGE_TEXT_CHARACTERS
        )
    ]
    ocr_pages: list[int] = []
    ocr_confidence_by_page: dict[int, float] = {}
    unreadable_page_indexes: set[int] = set()
    if ocr_page_indexes:
        try:
            import pypdfium2
            from rapidocr import RapidOCR
        except ImportError as exc:
            raise RuntimeError(
                "Local OCR dependencies are missing. Reinstall the project with "
                "`python -m pip install -e .` and try again."
            ) from exc

        with _PDFIUM_LOCK:
            document = pypdfium2.PdfDocument(pdf_bytes)
        try:
            ocr_engine = RapidOCR()
            for page_index in ocr_page_indexes:
                recognized_text, confidence = _recognize_page(
                    document, page_index, ocr_engine
                )
                ocr_pages.append(page_index + 1)
                if recognized_text:
                    page_text[page_index] = recognized_text
                elif len(page_text[page_index].strip()) < OCR_MIN_PAGE_TEXT_CHARACTERS:
                    unreadable_page_indexes.add(page_index)
                if confidence is not None:
                    ocr_confidence_by_page[page_index + 1] = confidence
        finally:
            with _PDFIUM_LOCK:
                document.close()

    unreadable_pages = [
        index + 1
        for index, value in enumerate(page_text)
        if not value.strip() or index in unreadable_page_indexes
    ]
    text = "\n\n".join(
        f"[Source page {index + 1}]\n{value.strip()}"
        for index, value in enumerate(page_text)
        if value.strip() and index not in unreadable_page_indexes
    )
    if not text:
        raise ValueError(
            "No readable text was found in the PDF, including after local OCR. "
            "Check scan quality and page orientation, or upload a clearer PDF."
        )
    if len(text) > MAX_EXTRACTED_CHARACTERS:
        raise ValueError(
            "The extracted PDF text exceeds the 500,000 character processing limit."
        )
    return PdfExtraction(
        text=text,
        page_count=len(page_text),
        ocr_pages=ocr_pages,
        ocr_confidence_by_page=ocr_confidence_by_page,
        unreadable_pages=unreadable_pages,
    )


def extract_prd_text(pdf_bytes: bytes) -> str:
    return extract_pdf_document(pdf_bytes).text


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


def _table_cells(line: str) -> list[str]:
    text = line.strip().removeprefix("|")
    if text.endswith("|") and not text.endswith(r"\|"):
        text = text[:-1]
    return [
        cell.replace(r"\|", "|").strip()
        for cell in re.split(r"(?<!\\)\|", text)
    ]


def _is_table_separator(line: str) -> bool:
    cells = _table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _markdown_story(
    markdown: str,
    body_font: str,
    bold_font: str,
    code_font: str,
    validation_score: float | None,
    validation_passed: bool | None,
    human_escalation: list[str],
    ocr_pages: list[int],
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
    table_cell_style = ParagraphStyle(
        "PRDTableCell",
        parent=styles["PRDBody"],
        fontSize=8,
        leading=10,
        spaceAfter=0,
    )
    table_header_style = ParagraphStyle(
        "PRDTableHeader",
        parent=table_cell_style,
        fontName=bold_font,
        textColor=colors.HexColor("#183153"),
    )

    story = []
    if ocr_pages:
        ocr_notice_style = ParagraphStyle(
            "PRDOCRNotice",
            parent=styles["BodyText"],
            fontName=bold_font,
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#674f00"),
            backColor=colors.HexColor("#fff6d8"),
            borderPadding=8,
            spaceAfter=12,
        )
        pages = ", ".join(map(str, ocr_pages))
        story.append(
            Paragraph(
                "Local OCR was applied to source page(s) "
                f"{pages}. OCR may misread text or flatten tables; verify it against "
                "the original PDF.",
                ocr_notice_style,
            )
        )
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

    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            flush_paragraph()
            flush_list()
            index += 1
            continue
        if (
            index + 1 < len(lines)
            and "|" in line
            and _is_table_separator(lines[index + 1].strip())
        ):
            flush_paragraph()
            flush_list()
            table_rows = [_table_cells(line)]
            column_count = len(table_rows[0])
            index += 2
            while index < len(lines) and "|" in lines[index]:
                row = _table_cells(lines[index])
                table_rows.append((row + [""] * column_count)[:column_count])
                index += 1
            table_rows = [
                (row + [""] * column_count)[:column_count] for row in table_rows
            ]
            table_data = [
                [
                    Paragraph(
                        (
                            f"<b>{_paragraph_text(cell, code_font)}</b>"
                            if row_index == 0
                            else _paragraph_text(cell, code_font)
                        ),
                        table_header_style if row_index == 0 else table_cell_style,
                    )
                    for cell in row
                ]
                for row_index, row in enumerate(table_rows)
            ]
            content_width = A4[0] - 104
            table = LongTable(
                table_data,
                colWidths=[content_width / column_count] * column_count,
                repeatRows=1,
                hAlign="LEFT",
                spaceBefore=4,
                spaceAfter=8,
            )
            table_style = [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf0f6")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
            if len(table_rows) > 1:
                table_style.append(
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#f8fafc")],
                    )
                )
            table.setStyle(TableStyle(table_style))
            story.append(table)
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
            index += 1
            continue
        item = re.match(r"^(?:[-*+]\s+|(\d+)[.)]\s+)(.+)$", line)
        if item:
            flush_paragraph()
            list_items.append((item.group(2), bool(item.group(1))))
            index += 1
            continue
        flush_list()
        paragraphs.append(line)
        index += 1

    flush_paragraph()
    flush_list()
    return story


def generate_prd_pdf(
    markdown: str,
    *,
    validation_score: float | None = None,
    validation_passed: bool | None = None,
    human_escalation: list[str] | None = None,
    ocr_pages: list[int] | None = None,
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
        ocr_pages or [],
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
