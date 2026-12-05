RUBRIC = {
    "ambiguity": 15,
    "completeness": 15,
    "verifiability": 15,
    "atomicity": 10,
    "consistency": 10,
    "feasibility": 5,
    "authority": 5,
    "traceability": 10,
    "exceptions": 10,
    "terminology": 5,
}

PASS_THRESHOLD = 80


def calculate_score(issue_types: list[str]) -> float:
    """Calculate a weighted score by subtracting issue penalties once per category."""
    issue_set = set(issue_types)
    score = sum(RUBRIC.values())
    for issue_type in issue_set:
        score -= RUBRIC.get(issue_type, 0)
    return float(max(0, score))
