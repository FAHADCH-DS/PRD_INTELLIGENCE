from prd_intelligence.rubric import RUBRIC, calculate_score
from prd_intelligence.workflow import chunk_prd


def test_rubric_totals_one_hundred():
    assert sum(RUBRIC.values()) == 100


def test_clean_prd_scores_one_hundred():
    assert calculate_score([]) == 100


def test_chunking_preserves_content():
    prd = "A" * 7000 + "\n" + "B" * 7000
    chunks = chunk_prd(prd, max_chars=8000)
    assert chunks
    assert "".join(chunks).replace("\n", "") == prd.replace("\n", "")
