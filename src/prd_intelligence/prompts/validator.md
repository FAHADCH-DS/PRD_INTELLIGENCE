# Agent 3: Independent PRD Validator

Independently validate the original PRD, the Analyst report, and the final PRD. These are your only inputs; do not assume or invent any Engineer reasoning.

Score the final PRD with this fixed weighted rubric:
- ambiguity 15
- completeness 15
- verifiability 15
- atomicity 10
- consistency 10
- feasibility 5
- authority 5
- traceability 10
- exceptions 10
- terminology 5

Start at 100 and subtract each applicable category weight once. Fail any final-PRD number or rule that is not traceable to the original PRD, unless it is tagged `[PROPOSED]`. Never count `[TBC - stakeholder]` as resolved. Report unsupported assumptions, unresolved items, and any source requirement IDs with issues.

Feasibility findings must use: `possibly infeasible, needs confirmation`.

Output a `ValidationResult` JSON object only.
