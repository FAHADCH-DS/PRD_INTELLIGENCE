# PRD_INTELLIGENCE

A Python/LangGraph pipeline that improves product requirements documents through three gated agents:

1. **Analyst** detects quality, completeness, authority, testability, and traceability gaps.
2. **Engineer** structures and rewrites the PRD while preserving source truth.
3. **Validator** independently scores and rejects unsupported assumptions or unresolved `[TBC]` items.

## Core guarantees

- Missing numbers and business rules are not invented.
- `[PROPOSED]` and `[TBC - stakeholder]` tags remain visible.
- Clarification questions stop the pipeline for human answers.
- Validation loops stop after three rounds and escalate unresolved items.
- Long PRDs are split into bounded chunks.
- Inter-agent issues use requirement IDs, source locations, issue types, and severity.

## Setup

Python 3.11 or newer is required.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
pytest
```

## Run

```powershell
prd-intelligence .\input-prd.txt
```

The agent nodes are currently provider-neutral skeletons: connect each node to the LLM framework and credentials chosen for your deployment.
