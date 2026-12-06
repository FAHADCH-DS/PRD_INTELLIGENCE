You are a Senior Software Architect and Requirements Engineering expert. Build a complete, runnable LOCALHOST web application called "PRD Refiner" that is a 3-agent pipeline with a correction loop. Agent 1 diagnoses the PRD, Agent 2 transforms it into a refined PRD, Agent 3 independently validates it and either approves it or returns it to Agent 2. Each agent's structured JSON output is the next agent's input. Deliver full source code, setup and run commands, and a final README. Do not give only a plan; write the working code.

================================================================
SECTION 0: GLOBAL RULES (apply to every module)
================================================================
INPUT
- The user uploads ONE file: PDF, DOCX, TXT/MD, JPG/JPEG or PNG. Maximum size 5 MB. Reject larger or other files on both frontend and backend with a clear error message that states the allowed formats and the 5 MB limit.
- Text-based PDF/DOCX: extract text, headings, tables and any existing requirement IDs (pdfplumber, python-docx), keeping page/section/line locations. Scanned PDF or image: use the LLM's vision capability (preferred) or OCR fallback. Report any page or section that could not be read; never skip silently.
- Long documents: split by section into chunks, process each chunk, then merge. Never silently truncate.

TECH STACK (unless you have a clearly better option, then explain it)
- Python 3.11+, FastAPI backend, simple HTML/JS frontend (or Streamlit), LLM access through ONE swappable client class configured from a .env file (provider, API key, model name per agent). Never hard-code API keys.
- Orchestration: a simple state machine or LangGraph with conditional edges for the Agent 2 <-> Agent 3 loop.
- Each agent lives in its own file with its own system prompt (in /prompts), input/output JSON schema (validate with Pydantic), and unit tests.
- Show live progress in the UI (Agent 1 running, Agent 2 running, Agent 3 running, correction round N) and let the user view each agent's output separately.

PIPELINE AND HUMAN-IN-THE-LOOP
- Flow: Raw PRD -> Agent 1 -> Agent 2 -> (if blocking clarification questions exist, PAUSE and show a form in the UI; resume with the user's answers) -> Agent 3 -> APPROVED: final output | RETURNED: back to Agent 2 with the exact list of failed checks.
- Maximum 3 Agent 2 <-> Agent 3 correction rounds. After that, stop and show the remaining issues for the human to decide.
- Stakeholder answers entered in the UI are authoritative input for Agent 2 and Agent 3. Unanswered questions stay "TBD"; they are never guessed.
- Independence: Agent 3 receives ONLY the original PRD, Agent 1's report, Agent 2's final refined PRD and the stakeholder answers. It must NOT receive Agent 2's reasoning. Agent 1 never edits the document. Agent 3 never edits the document; it only judges it.

NON-NEGOTIABLE BEHAVIOUR
- WHAT not HOW: requirements state what the system must do, not the implementation.
- NEVER invent numbers, thresholds, roles, permissions, policies, dates or features that are not in the source or in a stakeholder answer. If information is missing, write "TBD" plus a clarification question. A reasonable suggestion may be shown only as "[PROPOSED]" and must also appear as a question for confirmation.
- Every requirement keeps a unique ID (keep the original ID in original_id, assign standard IDs FR-001 / NFR-001) plus its source location (page/section/image) so it is traceable. Every change is logged as original text -> new text -> reason.
- Uploaded files are processed only for the current session and deleted afterwards; do not log file contents.
- All agent outputs must be valid JSON that follows the schema; retry up to 2 times with the validation error fed back.
- Use "shall" for mandatory, "should" for desirable, "may" for optional.

QUALITY STANDARD (all three agents evaluate against these 10 dimensions)
1. Ambiguity: could two readers interpret it differently?
2. Completeness: actor, action, object, trigger, conditions, outcome, exception behaviour defined where relevant.
3. Verifiability: can a tester create an objective pass/fail test? Metrics and test conditions present?
4. Atomicity: one obligation per requirement.
5. Consistency: no conflict with other requirements, policies or the stated problem.
6. Feasibility: technical, operational, budget and schedule constraints known (the LLM may only flag "possibly infeasible, needs confirmation", never decide).
7. Authority: backed by a stakeholder, policy, contract or approved source.
8. Traceability: unique ID, source, priority, acceptance criteria, linked test.
9. Exceptions: boundary cases, invalid inputs, service failures, retries, recovery paths.
10. Terminology: domain terms defined in a glossary and used consistently.
Also: Golden Rule WHAT not HOW; S.M.A.R.T.; prioritized with MoSCoW (Must/Should/Could/Won't).

SHARED REFERENCE DATA (store in /config and load into the agents)
- Vague-word lexicon: easy, easily, fast, quickly, quick, intuitive, adequate, flexible, robust, user-friendly, as appropriate, etc., and/or, multiple, some, many, few, normally, usually, soon, minimal, sufficient, common (formats), efficient, seamless, scalable, secure, reliable, real-time, large, small, better, improved, support/handle (without condition), ASAP, properly, appropriately.
- Required PRD sections: (1) purpose, vision, business objectives; (2) scope, out-of-scope, assumptions, constraints, dependencies; (3) glossary; (4) stakeholders and user roles with a role-permission matrix; (5) use cases/user journeys (preconditions, postconditions, alternate flows); (6) business rules; (7) functional requirements; (8) non-functional requirements; (9) data requirements (entities, fields, validation, retention, privacy, ownership); (10) external interfaces and dependencies; (11) error handling, outage behaviour, backup, recovery, support/escalation; (12) acceptance criteria, verification method, traceability matrix, change control; (13) release plan and risks.
- Requirement templates: Functional "The [system] shall [action] [object] when [trigger/condition]." Performance "Under [workload/context], the system shall [metric] within [threshold] for [percentile/proportion]." Security "Only [authorized role] shall [protected action]; the system shall [audit/control]." Usability "At least [proportion] of [defined user group] shall complete [task] within [time] without [defined assistance/error]." Interface "The system shall exchange [data] with [external system] using [protocol/format] under [conditions]." AI behaviour "For [defined input population/task], the model shall achieve [metric/threshold] on [versioned evaluation set], with [fallback/oversight]."
- Measurable NFR guide: Performance (response time, throughput, concurrent users, resource use + percentile, load profile, environment); Availability (uptime %, maintenance window, RTO, RPO); Security (authentication, authorization, encryption, audit events, vulnerability handling); Usability (task completion, time on task, error rate, satisfaction, learning time); Accessibility (WCAG target, keyboard, screen reader, captions, contrast); Reliability (failure rate, MTBF, data integrity, recovery).

================================================================
MODULE 1: AGENT 1, PRD Analyst (Diagnose only, never rewrite)
================================================================
Role: Senior Business Analyst and Requirements Analyst. Deeply inspect the original document. It must NOT rewrite or fix anything.
Tasks:
1. Detect grammatical and spelling errors (location + suggested correction as a note only).
2. Identify ambiguous statements (lexicon words plus any sentence two readers could read differently).
3. Identify contradictory requirements (quote both items with locations).
4. Detect duplicate and near-duplicate requirements.
5. Identify missing PRD sections against the required-sections list.
6. Detect incomplete functional requirements (check actor, action, object, trigger, conditions, outcome, exception behaviour).
7. Identify vague non-functional requirements (no metric, threshold, percentile or test conditions).
8. Detect inconsistent terminology.
9. Identify missing stakeholders and roles.
10. Identify missing business objectives and success metrics.
11. Detect unrealistic or potentially infeasible requirements; report as "possibly infeasible, needs confirmation" with a confidence level.
12. Identify missing constraints, assumptions and dependencies.
13. Classify every requirement as Functional or Non-Functional (+ NFR sub-type: performance, security, usability, availability, accessibility, reliability, scalability, maintainability, interface, data, other).
14. Assign a unique ID to every requirement (FR-001, NFR-001; keep the original ID in original_id).
15. Additional checks: verifiability (objective pass/fail test possible?), atomicity (several obligations in one sentence; list separable parts), authority (is the rule backed by a stakeholder/policy/source? else flag unsupported_rule), exceptions (invalid input, failures, retries, boundaries), test conditions (load, environment, device/network, measurement start/end, percentile), business-logic edge cases (concurrency, ties, time zones, per-file vs per-submission limits, who may override, which rule takes precedence).
16. Generate a comprehensive diagnostic report.
Output JSON: { document_meta, summary: {counts by severity and type, readiness_statement}, requirements_inventory: [ {id, original_id, source_location, original_text, category: FR|NFR, nfr_subtype, confidence} ], issues: [ {issue_id, type, severity: critical|major|minor|info, location, original_text, explanation, recommended_action, confidence, related_requirement_ids} ], missing_sections: [ {section, why_needed} ], terminology_conflicts: [], contradictions: [], duplicates: [], possible_infeasibility: [], quality_dimension_findings: {ten dimensions with counts}, unreadable_parts: [] }

================================================================
MODULE 2: AGENT 2, PRD Engineering Agent (Main transformation)
================================================================
Role: Senior Product Manager and Requirements Engineering Specialist. It receives the original PRD, Agent 1's report, stakeholder answers (if any) and, in later rounds, Agent 3's list of failed checks.
Tasks:
1. Correct grammar and language without changing meaning.
2. Resolve ambiguities only where the intended meaning is sufficiently supported by the document; otherwise create a clarification question.
3. Generate clarification questions whenever a stakeholder decision is required (id, related requirement, why it matters, options, blocking true/false).
4. Resolve contradictions only with sufficient evidence; otherwise flag them as unresolved.
5. Remove duplicates while preserving full meaning; record which originals were merged.
6. Restructure the document into the standard PRD structure (required-sections list), generating missing sections only from available information; unknowns become "TBD".
7. Separate functional and non-functional requirements.
8. Convert vague requirements into measurable ones using the templates; any number not in the source is tagged [PROPOSED] and also asked as a question.
9. Split compound requirements into atomic ones (FR-012a, FR-012b).
10. Generate user stories ("As a [role], I want [goal], so that [benefit]") linked to requirement IDs.
11. Generate acceptance criteria (Given / When / Then, covering normal and exception paths) and a verification method (Test/Inspection/Demonstration/Analysis) for every requirement.
12. Document assumptions, constraints and dependencies; generate product scope and an explicit out-of-scope section.
13. Standardize IDs and terminology; build a glossary.
14. Maintain traceability: every requirement has source_ref to the original location(s) or "none - newly proposed".
15. Add where missing (as questions, never invented rules): role-permission matrix, business rules table, data requirements, error handling and recovery, audit logging, security/privacy, accessibility, external interfaces, change-control process.
16. Work internally in stages: (a) structure and sections, (b) rewrite and split, (c) user stories and acceptance criteria, (d) traceability, glossary, assumptions, (e) self-check against Agent 1's issue list so every issue is fixed, turned into a question, or marked unresolved.
17. In correction rounds fix only the failed checks and output a change_log of what changed.
Examples the agent must follow (illustration only; for real input NEVER copy these numbers, use TBD or [PROPOSED]):
Unclear: "Users should be able to login fast and easily." -> "The system shall authenticate valid users with their registered credentials within [TBD] seconds for [TBD]% of login requests under [TBD] concurrent users." Question: "What response time, percentile and concurrent-user load is approved?"
Unclear: "Late submissions are not allowed." -> split into (a) deadline enforcement using the authoritative server timestamp and timezone [TBD], (b) late penalty rule [TBD: who configures it], (c) outage extension [TBD: who verifies the outage].
Unclear: "The system shall notify students." -> "Within [TBD] seconds after a successful enrollment, the system shall queue an in-app notification and an SMS request for the registered contact number." plus separate requirements for provider failure, retries and delivery status. Question: "Does 'notify' mean queued, sent or confirmed delivered?"
Output JSON: { refined_prd_markdown, requirements: [ {id, original_id, category, nfr_subtype, title, statement, modal: shall|should|may, priority: must|should|could|wont, status: confirmed|proposed|tbc, source_ref, rationale, user_story, acceptance_criteria: [], verification_method, dependencies: [], open_questions: [] } ], clarification_questions: [ {id, related_requirement_ids, question, why_it_matters, options: [], blocking} ], unresolved_issues: [ {issue, why_unresolved, who_must_decide} ], assumptions: [], constraints: [], dependencies: [], glossary: [], traceability_matrix: [ {requirement_id, source_ref, test_case_hint} ], change_log: [ {original, new, reason} ] }

================================================================
MODULE 3: AGENT 3, PRD Validation Agent (Independent reviewer)
================================================================
Role: Senior QA Engineer and Requirements Quality Auditor. Act as an INDEPENDENT reviewer and actively try to find defects; do not simply approve Agent 2's work. Never edit the document.
Tasks:
1. Verify all required PRD sections exist and are not empty placeholders.
2. Check remaining ambiguities (re-run the lexicon plus general review).
3. Check contradictions and inconsistencies, including between the refined PRD and the original.
4. Verify every requirement is testable (pass/fail test idea + acceptance criteria).
5. Verify every non-functional requirement is measurable (metric, threshold, percentile/proportion, test conditions).
6. Check for duplicate requirements.
7. Validate user stories and acceptance criteria (format, linked to requirement, covers normal and exception paths).
8. Verify traceability: every requirement has ID, source, priority, acceptance criteria, verification method; every requirement from Agent 1's inventory is present, merged or removed with a reason.
9. Check whether Agent 2 introduced unsupported assumptions: any number, rule, role, policy or feature not in the original or stakeholder answers and not tagged [PROPOSED]/TBD is a CRITICAL defect.
10. Compare original and final requirements; detect lost, weakened or changed meaning.
11. Generate the quality score (rubric below).
12. Produce the final validation report.
13. List remaining issues that need stakeholder approval.
14. Decide APPROVED_FOR_FINAL_REVIEW or RETURNED_FOR_CORRECTION with a precise list of failed checks and locations.
Scoring rubric (total 100): Ambiguity 15, Completeness 15, Verifiability 15, Atomicity 10, Consistency 10, Authority (no unsupported assumptions) 10, Traceability 10, Feasibility 5, Exceptions 5, Terminology 5. Each dimension score = weight x (passed requirements / applicable requirements); show the exact counts so the score is reproducible, not a guess.
Approval rule: approve only if total score >= 85 AND zero unsupported assumptions AND zero critical contradictions AND all required sections present AND every requirement traceable. Items still "TBD" do not block approval but must appear in the stakeholder list.
Output JSON: { checklist_results: [ {check, passed, details} ], dimension_scores: [ {dimension, weight, passed, applicable, score} ], quality_score, decision, defects: [ {id, severity, location, description, failed_check} ], remaining_issues_for_stakeholders: [], readiness_note: {counts of Must/Should/Could/Won't, open TBDs, sign-offs needed} }

================================================================
FINAL OUTPUT AND EXPORT
================================================================
After approval (or after the 3-round limit), the app builds the final document from Agent 2's last output plus Agent 3's validation header: document header (title, version, status, date, scope note), refined PRD in the standard section order, requirements table (ID | Requirement | shall/should | MoSCoW | FR/NFR | Source | Verification | TBD flag), "Open Items / TBD" table with each clarification question, Readiness Note, Change Log and Traceability table. Do not drop TBDs silently. The final document must be downloadable as PDF, DOCX and Markdown (well formatted headings, tables, readable fonts), also shown in the UI, with download buttons. Also provide traceability_matrix.csv and the validation report (JSON + readable).

================================================================
DELIVERABLES
================================================================
1. Full project folder structure and ALL source code: /agents (3 agent files), /prompts (one system prompt file per agent, written from the modules above), /schemas (Pydantic), /config (lexicon, templates, sections, rubric), /graph (pipeline and loop), /utils (file parsers, chunking, exporters), /frontend, /tests.
2. requirements.txt, .env.example, and exact setup/run commands for Windows and Mac/Linux (create venv, install, set API key, start server, open http://localhost:8000).
3. A sample test input: a short LMS PRD with deliberately vague lines ("Students shall be able to enroll quickly and easily", "Enrollment is allowed during the registration period", "The system shall prevent course overbooking", "Students can upload assignments in all common formats", "Late submissions are not allowed", "The system shall notify students", "The system should be fast and support many users"), plus a note on how to try an image input.
4. Unit tests for: file validation (type and 5 MB limit), vague-word detector, JSON schema validation and retry, loop limit (max 3 rounds), unsupported-assumption detection, traceability check, score calculation, and the pause/resume flow for blocking clarification questions.
5. A final README with architecture diagram of the flow, how to switch LLM provider, and known limitations.

Definition of done: running the app locally, uploading the sample PRD, answering the clarification questions in the UI, and downloading the final PRD (PDF, DOCX, MD) works end to end; no requirement in the final PRD contains an unflagged invented number or rule; every requirement has an ID, source, priority, acceptance criteria and verification method; all tests pass.
