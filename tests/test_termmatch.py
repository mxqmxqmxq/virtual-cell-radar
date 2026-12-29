import json
from pathlib import Path

import pytest

from aivc.termmatch import any_term_matches, compile_term, paper_text

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "term_match_cases.json").read_text(encoding="utf-8")
)


def test_case_file_shape():
    assert CASES["version"] == 1 and len(CASES["cases"]) >= 25


@pytest.mark.parametrize("c", CASES["cases"], ids=lambda c: f"{c['term']}|{c['note']}")
def test_term_match_cases(c):
    pat = compile_term(c["term"])
    assert bool(pat.search(c["text"])) is c["match"]


def test_paper_text_and_any_term_matches():
    txt = paper_text("Virtual cells", None, ["foo", "bar"])
    assert txt == "Virtual cells\n\nfoo ; bar"
    pats = [compile_term("virtual cell"), compile_term("zzz")]
    assert any_term_matches(txt, [p for p in pats if p is not None])
    assert not any_term_matches("unrelated", [p for p in pats if p is not None])
