"""안건 초록 (#260): 추출된 값만으로 만든 한국어 문장, LLM 초록이 있으면 그것을 쓴다."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from abstract import agenda_abstract
from demo_cache import BUNDLED_CACHE_DIR, load_cache

from kic_proxy_agent.schemas import AgendaType


def _results(ticker: str) -> dict:
    state, _ = load_cache(BUNDLED_CACHE_DIR / f"real_{ticker}.json.gz")
    return {r.agenda.proposal_number: r for r in state["agenda_results"].values()}


def test_abstract_uses_extracted_values() -> None:
    mrvl = _results("MRVL")
    assert agenda_abstract(mrvl["2"]) == (
        "경영진 보수에 대해 주주 의견을 묻는 권고 투표입니다. CEO 총보수는 $25.1M로 전년보다 "
        "22.1% 줄었습니다. 작년 찬성률은 82.8%였습니다. 이사회는 찬성을 권고했습니다."
    )
    assert "독립이사·보수위원장이며 다른 상장사 2곳" in agenda_abstract(mrvl["1C"])
    assert "의장을 독립이사로 둘 것" in agenda_abstract(mrvl["4"])
    assert agenda_abstract(mrvl["4"]).endswith("이사회는 반대를 권고했습니다.")


@pytest.mark.parametrize("ticker", ["AMZN", "MRVL", "MU"])
def test_every_abstract_is_short_korean(ticker: str) -> None:
    for number, res in _results(ticker).items():
        text = agenda_abstract(res)
        assert 25 <= len(text) <= 150, (number, len(text), text)
        assert "None" not in text and res.agenda.agenda_id not in text


def test_missing_values_are_left_out_and_llm_abstract_wins() -> None:
    res = _results("MRVL")["2"]
    bare = res.model_copy(
        update={
            "agenda": res.agenda.model_copy(
                update={
                    "extracted_facts": {},
                    "prior_year_support_pct": None,
                    "management_rec": None,
                }
            )
        }
    )
    assert agenda_abstract(bare) == (
        "경영진 보수에 대해 주주 의견을 묻는 권고 투표입니다. 이사회 권고는 확인되지 않았습니다."
    )
    other = bare.agenda.model_copy(
        update={"agenda_type": AgendaType.SHAREHOLDER_PROPOSAL, "title": "Proposal on Widgets"}
    )
    assert "“Proposal on Widgets”" in agenda_abstract(bare.model_copy(update={"agenda": other}))
    draft = res.selected_draft.model_copy(update={"abstract_ko": " LLM이 쓴 초록 "})
    assert agenda_abstract(res.model_copy(update={"selected_draft": draft})) == "LLM이 쓴 초록"


@pytest.mark.parametrize(
    "title",
    [
        "Request to Cease DEI Efforts",
        "Stockholder Proposal to Abolish Net Zero Goals",
        "Proposal to Eliminate Special Meeting Rights",
        "Proposal on Climate Strategy",
    ],
)
def test_unclear_or_reversed_proposals_show_the_title(title: str) -> None:
    res = _results("MRVL")["4"]
    agenda = res.agenda.model_copy(update={"title": title})
    text = agenda_abstract(res.model_copy(update={"agenda": agenda}))
    assert f"“{title}”" in text and "요구합니다" not in text


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        (
            "경영진 보수에 대한 권고 투표로, CEO 총보수는 $25.1M이고 전년보다 22.1% 줄었습니다.",
            True,
        ),
        ("경영진 보수에 대한 권고 투표로, CEO 총보수는 $91.7M입니다.", False),  # 없는 숫자
        ("경영진 보수 안건으로 반대해야 합니다.", False),  # 의견
        ("경영진 보수 안건입니다. " * 20, False),  # 너무 김
    ],
)
def test_llm_abstract_is_checked_before_shown(written: str, shown: bool) -> None:
    res = _results("MRVL")["2"]
    draft = res.selected_draft.model_copy(update={"abstract_ko": written})
    text = agenda_abstract(res.model_copy(update={"selected_draft": draft}))
    assert (text == written.strip()) is shown


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Election of Directors", "이사 선임을 묻는 안건입니다."),
        ("Election of Director", "이사 선임을 묻는 안건입니다."),
        ("Election of Director: Jane Doe", "이사 후보 Jane Doe의 선임을 묻는 안건입니다."),
    ],
)
def test_director_title_without_name_does_not_leak_suffix(title: str, expected: str) -> None:
    res = _results("MRVL")["1C"]
    agenda = res.agenda.model_copy(
        update={"title": title, "extracted_facts": {}, "management_rec": None}
    )
    bare = res.model_copy(
        update={
            "agenda": agenda,
            "selected_draft": res.selected_draft.model_copy(update={"abstract_ko": None}),
        }
    )
    text = agenda_abstract(bare)
    assert text.startswith(expected), text
    assert "후보 s" not in text
