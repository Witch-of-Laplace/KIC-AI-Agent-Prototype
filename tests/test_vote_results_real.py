"""이슈 #6: 실제 8-K Item 5.07 발췌(tests/fixtures/real_excerpts)로 형식 변형 회귀 테스트.

값은 각 fixture 상단 주석의 EDGAR 원문(공개 공시)에서 그대로 옮긴 것이다.
"""

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.vote_results import parse_item_507, say_on_pay_result
from kic_proxy_agent.schemas import AgendaType

FIX = Path(__file__).parent / "fixtures" / "real_excerpts"


def _parse(name: str) -> tuple[list, list[str]]:
    skipped: list[str] = []
    html = (FIX / name).read_text(encoding="utf-8")
    return parse_item_507(html, cik="1", accession_number="ACC", skipped=skipped), skipped


@pytest.mark.parametrize(
    ("name", "date", "votes"),
    [
        # 안건 제목이 표 안 셀, 'Number of Votes' 위 머리행 (Clorox 2024)
        (
            "clorox_2024_title_in_table.htm",
            "2024-11-20",
            (83_241_298, 5_474_458, 489_942, 17_145_925),
        ),
        # '• 117,787,536 votes for' 글머리 행이 한 줄씩 다른 표 (FedEx 2025)
        ("fedex_2025_bullets.htm", "2025-09-29", (117_787_536, 67_893_921, 413_571, 20_916_564)),
        # 'FOR: 32,298,662' 문단 한 줄씩 (Corpay 2026)
        ("corpay_2026_label_colon.htm", "2026-05-07", (32_298_662, 25_664_167, 38_163, 4_941_801)),
        # '66,960,362 shares for the proposal, …' 한 문장 (ITT 2025)
        ("itt_2025_sentence.htm", "2025-05-21", (66_960_362, 7_081_678, 93_688, 3_160_472)),
    ],
)
def test_real_say_on_pay_formats(name: str, date: str, votes: tuple[int, int, int, int]) -> None:
    results, _ = _parse(name)
    sop = say_on_pay_result(results)
    assert sop is not None
    assert sop.meeting_date == date
    assert (sop.votes_for, sop.votes_against, sop.abstentions, sop.broker_non_votes) == votes
    assert sum(r.agenda_type is AgendaType.SAY_ON_PAY for r in results) == 1


def test_real_shareholder_proposals_and_plans_are_not_say_on_pay() -> None:
    results, _ = _parse("fedex_2025_bullets.htm")
    kinds = [r.agenda_type for r in results]
    # 주식 보상 계획 개정(Proposal 4)·주주제안(Proposal 5)은 say-on-pay가 아니다
    assert kinds == [
        AgendaType.SAY_ON_PAY,
        AgendaType.AUDITOR_RATIFICATION,
        AgendaType.OTHER,
        AgendaType.SHAREHOLDER_PROPOSAL,
    ]
    corpay, _ = _parse("corpay_2026_label_colon.htm")
    shp = [r for r in corpay if r.agenda_type is AgendaType.SHAREHOLDER_PROPOSAL]
    assert [(r.votes_for, r.votes_against) for r in shp] == [(17_353_969, 40_578_084)]


def test_real_against_and_withheld_columns_are_skipped_not_guessed() -> None:
    # 'Against'와 'Withheld'가 한 표에 함께 있으면 반대 수를 확신할 수 없어 결과를 만들지 않는다 (RBI 2025)
    results, skipped = _parse("rbi_2025_against_withheld.htm")
    assert say_on_pay_result(results) is None
    assert any("머리행 항목 중복" in s for s in skipped)
    assert all(r.agenda_type is not AgendaType.SAY_ON_PAY for r in results)


def test_real_director_rows_are_skipped_with_reason() -> None:
    results, skipped = _parse("clorox_2024_title_in_table.htm")
    assert any("이름 행 11개" in s for s in skipped)
    assert AgendaType.DIRECTOR_ELECTION not in [r.agenda_type for r in results]


def test_real_director_paragraphs_do_not_become_other_results() -> None:
    # 'Name / FOR: n / AGAINST: n' 문단이 후보마다 반복돼도 이름만 설명인 OTHER 결과를 만들지 않는다 (Corpay)
    results, skipped = _parse("corpay_2026_label_colon.htm")
    assert [r for r in results if r.agenda_type is AgendaType.OTHER] == []
    assert [r.agenda_type for r in results] == [
        AgendaType.AUDITOR_RATIFICATION,
        AgendaType.SAY_ON_PAY,
        AgendaType.SHAREHOLDER_PROPOSAL,
    ]
    assert sum("이사 후보별 결과" in s for s in skipped) == 12


def test_real_appointment_of_auditors_is_auditor_ratification() -> None:
    # 'Appointment of KPMG LLP as the Company's auditors …' (RBI, 캐나다식 감사인 선임)
    results, _ = _parse("rbi_2025_against_withheld.htm")
    auditor = [r for r in results if r.agenda_type is AgendaType.AUDITOR_RATIFICATION]
    assert [(r.votes_for, r.votes_against) for r in auditor] == [(386_532_921, 15_024_384)]


def test_real_in_favor_sentence_oracle_2024() -> None:
    # '1,806,791,973 shares in favor, 508,390,449 shares against, … shares abstaining' (Oracle 2024)
    results, _ = _parse("oracle_2024_in_favor.htm")
    sop = say_on_pay_result(results)
    assert sop is not None
    assert sop.meeting_date == "2024-11-14"
    assert (sop.votes_for, sop.votes_against, sop.abstentions, sop.broker_non_votes) == (
        1_806_791_973,
        508_390_449,
        7_129_921,
        250_464_124,
    )
    assert [r.agenda_type for r in results] == [
        AgendaType.SAY_ON_PAY,
        AgendaType.AUDITOR_RATIFICATION,
        AgendaType.SHAREHOLDER_PROPOSAL,
    ]


def test_real_record_date_is_not_meeting_date_snowflake_2025() -> None:
    # 본문 첫 날짜는 기준일('May 8, 2025, the record date') — 주총일은 표지 보고 사건일 July 2, 2025
    results, _ = _parse("snowflake_2025_record_date.htm")
    sop = say_on_pay_result(results)
    assert sop is not None
    assert sop.meeting_date == "2025-07-02"
    assert (sop.votes_for, sop.votes_against) == (63_012_394, 145_942_393)
