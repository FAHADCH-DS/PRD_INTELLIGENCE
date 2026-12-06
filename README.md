# PRD_INTELLIGENCE

A Python/LangGraph pipeline that analyzes, improves, and independently validates product requirements documents.

## What it does

1. **Analyst** checks PRD quality, completeness, authority, testability, traceability, and ambiguity.
2. **Clarification gate** asks only when the source has genuinely ambiguous or conflicting intent. Missing facts do not block drafting; they remain `[TBC - stakeholder]`.
3. **Engineer** produces a complete PRD, refines requirements, and records exact source text, locations, changes, and lineage.
4. **Validator** independently compares source statements with refined requirements, reports semantic mismatches, and sends them through up to three correction rounds. The application calculates the weighted score deterministically from the validator's issue categories.

The Analyst creates a source-ordered inventory with exact quotes and classifications; the application verifies those quotes against the extracted PRD and assigns stable source IDs and locations. The analyst classifies findings as ambiguous, missing, incorrect, or conflicting. The web results show findings with source locations and suggested improvements. The Engineer produces a complete standalone PRD and a detailed traceability register; the pipeline renders the register into the final document and normalizes recognized section headings. Deterministic checks detect missing/invalid lineage, altered source quotes, untraceable additions, and requirements marked as not meaning-preserving. Agent 3 receives the structured inventory, refined requirements, dispositions, and those checks for an independent semantic comparison.

These controls improve auditability and catch many omissions, but LLM extraction and semantic comparison cannot guarantee perfect fidelity. Review the source inventory, flagged findings, unresolved `[TBC - stakeholder]` items, OCR text, and generated PRD before treating it as approved.

## Requirements

- Python 3.11+
- An API key for an OpenAI-compatible chat-completions endpoint

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

To configure Gemini, create a free API key in [Google AI Studio](https://aistudio.google.com/apikey), then run this command from the project folder:

```powershell
.\.venv\Scripts\python.exe -m prd_intelligence.configure_gemini
```

The key is entered with hidden input and saved outside the project in your Windows user profile, not in Git or the project files. The Gemini setup uses the `gemini-3.5-flash-lite` model. After setup, run the CLI as usual. Compatible hosted providers and local servers can instead be configured with the `PRD_INTELLIGENCE_API_KEY`, `PRD_INTELLIGENCE_BASE_URL`, and `PRD_INTELLIGENCE_MODEL` environment variables. The base URL should be the API root, typically ending in `/v1`.

Optional: set `PRD_INTELLIGENCE_TIMEOUT` to change the request timeout in seconds (default: `120`).

## Run the local PDF web app

Start the browser interface from the project folder:

```powershell
prd-intelligence-web
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765), choose a text-based or scanned PRD PDF, and select **Analyze and create improved PDF**. Selectable text is extracted directly; image-only pages are rendered and OCR'd locally on your computer using the default English/Chinese models. The OCR models run locally and do not send page images to a third party. OCR can misread text and flatten tables, so the results page and generated PDF identify OCR-processed pages and require those results to be checked against the source. Missing facts are marked `[TBC - stakeholder]` and do not block drafting. Deterministic lineage checks flag newly introduced numeric values, including values followed by a TBC marker. If a genuine ambiguity or contradiction would require guessing, the app saves the run and asks for stakeholder clarification before continuing. Incomplete runs appear under **Resume a saved analysis** and can continue without re-uploading or re-running completed stages. Download the newly typeset improved PRD PDF and its JSON analysis report from the results page. The PDF includes the validation score and any items needing review. The server binds to loopback only and does not save uploaded PDF bytes.

To support resume, extracted PRD text, clarification metadata, and workflow outputs are retained in a local SQLite database at `%APPDATA%\prd-intelligence\runs.sqlite3` on Windows (or the user data directory on other platforms). The database is local and is not encrypted; access is governed by the operating system's user-file permissions. If a model or workflow error stops a run, it is marked failed and remains available to retry from its last completed checkpoint. Extracted text is also sent to the configured Gemini API for analysis. Do not upload confidential information unless permitted by your organization.

PDF input is limited to 10 MB, 250 pages, and 500,000 extracted or OCR'd characters. Low-confidence OCR and pages with no recognized text are flagged for stakeholder review; if no readable text is found in the document, analysis stops with an actionable error. The first scanned PDF can take longer while the local OCR engine initializes. Output is a clean, newly typeset PDF; it does not preserve the source PDF's original layout or graphics.

Extracted/OCR'd text is sent to the configured model API for analysis and improvement; original page images remain local. OCR currently uses English/Chinese models. Do not upload confidential information unless permitted by your organization. Review OCR-derived text, the validation result, and any stakeholder escalations before treating the generated document as approved or correct.

## Deploy on Render

The repository includes a `render.yaml` Blueprint for a secured Render web service. In Render, create a new Blueprint from this GitHub repository and provide the requested `PRD_INTELLIGENCE_API_KEY`, `PRD_INTELLIGENCE_AUTH_USERNAME`, and `PRD_INTELLIGENCE_AUTH_PASSWORD` values in Render's environment setup. Use a unique password of at least 16 characters; do not reuse an account password. The Gemini model and API endpoint are preconfigured. The service uses HTTPS at Render's edge, requires HTTP Basic authentication, and accepts state-changing requests only from the same HTTPS origin. `/healthz` is an unauthenticated health-check endpoint and does not expose PRD data.

The Blueprint selects a 1 CPU / 2 GB web instance and a 1 GB persistent disk for OCR and resumable-run storage. Render currently lists this compute at about $25/month and SSD storage at $0.25/GB/month ([Render pricing](https://render.com/pricing)); check the current estimate in Render before creating the service. Model API usage is billed separately. Run data, including extracted PRD text and generated reports, is stored in plaintext SQLite under `/var/data/prd-intelligence`; anyone who has the shared Basic Auth credentials can access the same app and saved runs. This is a single-user/private-demo setup, not a multi-tenant service. Do not upload confidential PRDs unless permitted by your organization.

## Run from the command line

```powershell
prd-intelligence .\input-prd.pdf
```

The CLI accepts text files and text-based or scanned PDFs. Scanned pages are OCR'd locally using the same English/Chinese models as the web app, and the JSON report records extraction details and review warnings. By default, it writes `input-prd.improved.pdf` and `input-prd.improved.report.json` beside the input. To save Markdown instead:

```powershell
prd-intelligence .\input-prd.pdf --output .\improved-prd.md --report .\analysis.json
```

Missing facts are marked `[TBC - stakeholder]` and do not block generation. For blocking ambiguity or conflict, the CLI asks for clarification interactively; if run non-interactively, it saves the run and prints instructions to resume it in an interactive terminal. Every run prints a run ID. To resume an incomplete run:

```powershell
prd-intelligence --resume <run-id>
```

The CLI writes the improved PRD and JSON report even when validation or OCR requires human review, then exits with a non-zero status for unresolved escalation or errors. Intermediate agent state and extracted text are retained in the same local SQLite database described above; uploaded PDF bytes are not retained.

## Development

```powershell
pytest
ruff check .
```

Tests mock the model endpoint; they do not require API credentials or make network requests.
