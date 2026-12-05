# PRD_INTELLIGENCE workspace

- Build a Python 3.11+ package using LangGraph.
- Preserve exactly three logical agents: Analyst, Engineer, and Validator.
- Treat clarification questions as a human gate; never guess through unresolved gaps.
- Use Pydantic models for inter-agent JSON contracts.
- Never infer a missing number or business rule without an explicit [PROPOSED] or [TBC] tag.
- The Validator receives only the original PRD, Analyst report, and final PRD; it must not receive Engineer reasoning.
- Limit review loops to three rounds, then escalate unresolved items to a human.
