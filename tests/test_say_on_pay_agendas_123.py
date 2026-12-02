"""이슈 #123: 평가 표본에서 SAY_ON_PAY 안건이 빠지던 원인 (분류 정규식·안건 헤딩 감지·번호 없는 안건).

발췌는 평가 표본 DEF 14A 원문 구조를 줄인 합성 HTML이다 (회사명은 주석에만).
"""

import pytest

from kic_proxy_agent.ingest.agenda_builder import build_agendas, classify
from kic_proxy_agent.ingest.def14a_parser import Section, classify_heading, parse_def14a
from kic_proxy_agent.schemas import AgendaType

SOP = AgendaType.SAY_ON_PAY
BODY = (
    "<p>We are asking stockholders to approve, on an advisory basis, the compensation of our "
    "named executive officers.</p><p>The Board recommends that you vote FOR this proposal.</p>"
)
NEXT = "<p><b>PROPOSAL 9: RATIFICATION OF AUDITORS</b></p><p>Ratify Synth LLP as auditors.</p>"
T_ROW = "<table><tr><td>{}</td><td>{}</td></tr></table>"


def _kind(heading: str) -> str | None:
    sec = Section(doc_id="SEC-X", key="X", name=heading, heading=heading, page=1, text="")
    cls = classify(sec)
    return cls[1] if cls else None


def _sop(html: str):
    res = build_agendas(parse_def14a(html))
    return [a for a in res.agendas if a.agenda_type is SOP], res


@pytest.mark.parametrize(
    ("heading", "kind"),
    [
        # BMRN·SWKS·ODFL·HALO: 소유격·연도가 낀 문구
        (
            (
                "To approve, on an advisory basis, the compensation of the Company's Named Executive "
                "Officers"
            ),
            "say_on_pay",
        ),
        (
            (
                "Approval, on an Advisory Basis, of the Compensation of the Company’s Named Executive "
                "Officers"
            ),
            "say_on_pay",
        ),
        ("Advisory vote on compensation of Skyworks’ named executive officers", "say_on_pay"),
        ("Approval of the 2025 compensation of our named executive officers", "say_on_pay"),
        ("Non-Binding Vote to Approve Named Executive Officer Compensation", "say_on_pay"),
        ("Advisory, non-binding vote to approve executive compensation", "say_on_pay"),
        (
            "NON-BINDING ADVISORY VOTE TO APPROVE NAMED EXECUTIVE OFFICERS’ COMPENSATION",
            "say_on_pay",
        ),
        # 안전장치: 빈도·보상 계획·주주제안은 say-on-pay가 아니다
        (
            (
                "Advisory vote on the frequency of future votes on the compensation of the Company's "
                "named executive officers"
            ),
            "say_on_frequency",
        ),
        ("Advisory vote on executive compensation every ONE year", "say_on_frequency"),
        ("Approval of the 2026 Equity Incentive Plan", "equity_plan"),
        (
            "Shareholder proposal regarding the compensation of our named executive officers",
            "shareholder_proposal",
        ),
    ],
)
def test_classify_phrasings(heading: str, kind: str | None) -> None:
    assert _kind(heading) == kind


@pytest.mark.parametrize(
    ("title", "key"),
    [
        ("(Proposal 2)", "PROP-2"),
        ("Election of Directors (Proxy Item No. 1)", "PROP-1"),
        ("19. Proposal 3: Advisory Vote", "PROP-3"),
        ("ITEM II", "PROP-2"),  # THG 로마 숫자 (대문자만)
        ("Item in Focus", None),
        ("(Item 1 on Proxy Card)", None),  # CHTR: 괄호가 번호 바로 뒤에서 닫히지 않음
        ("Vote Required to Approve Proposal 4", None),
    ],
)
def test_classify_heading_forms(title: str, key: str | None) -> None:
    got = classify_heading(title)[0]
    assert (got if got.startswith("PROP-") else None) == key


@pytest.mark.parametrize(
    ("head", "title"),
    [
        # EXEL·SOLS: 굵지 않은 번호 줄 다음 제목 줄
        (
            (
                "<p>PROPOSAL 4</p><p>ADVISORY VOTE ON THE COMPENSATION OF THE NAMED EXECUTIVE "
                "OFFICERS</p>"
            ),
            "ADVISORY VOTE ON THE COMPENSATION OF THE NAMED EXECUTIVE OFFICERS",
        ),
        # SWKS: 번호만 든 한 행 표 다음 굵은 제목
        (
            (
                "<table><tr><td>\u200b</td><td>PROPOSAL 3:</td></tr></table><p><b>ADVISORY VOTE ON "
                "THE COMPENSATION OF OUR NAMED EXECUTIVE OFFICERS</b></p>"
            ),
            None,
        ),
        # EL·ITT·TREX: 제목 줄(굵거나 아니거나) 다음 괄호 번호 줄
        (
            "<p>Advisory Vote to Approve Executive Compensation</p><p>(Item 3)</p>",
            "Advisory Vote to Approve Executive Compensation",
        ),
        (
            "<p>Advisory Vote to Approve Executive Compensation</p><p>(PROXY ITEM NO. 3)\u200b</p>",
            None,
        ),
        (
            "<p><b>Advisory Vote on Executive Compensation</b></p><p><b>(Proposal 2)</b></p>",
            "Advisory Vote on Executive Compensation",
        ),
        # EL: 한 문단 끝 괄호 번호
        (
            "<p>Advisory Vote to Approve Executive Compensation (Item 3)</p>",
            "Advisory Vote to Approve Executive Compensation",
        ),
        # CG: 번호 칸 옆 제목 칸 / SEIC: 문장형 제목 칸 / FDX: 폭 없는 공백 번호 칸, 다음 행 제목
        (
            T_ROW.format(
                "Item 4", "Non-Binding Vote to Approve Named Executive Officer Compensation"
            ),
            None,
        ),
        (T_ROW.format("Proposal 2", "Advisory vote on executive compensation."), None),
        (
            (
                "<table><tr><td>Proposal 2\u200b</td></tr><tr><td>Advisory Vote to Approve Named "
                "Executive Officer Compensation\u200b</td></tr></table>"
            ),
            None,
        ),
        # APD: 번호 칸 옆은 본문, 다음 행이 제목
        (
            (
                "<table><tr><td>PROPOSAL 2</td><td>The Board recognizes the interest our shareholders "
                "have in the Company’s executive officer compensation program.</td></tr><tr><td>"
                "Advisory Vote on Executive Officer Compensation</td></tr></table>"
            ),
            "Advisory Vote on Executive Officer Compensation",
        ),
        # CPAY: 목차 번호가 앞에 붙은 굵지 않은 제목
        (
            "<p>19. Proposal 3: Advisory Vote to Approve Named Executive Officer Compensation</p>",
            "Advisory Vote to Approve Named Executive Officer Compensation",
        ),
        # HSY·EME·NET·DT·LVS 등: 두 줄로 나뉜 굵은 제목
        (
            (
                "<p><b>PROPOSAL NO. 3 – ADVISORY VOTE ON</b></p><p><b>NAMED EXECUTIVE OFFICER "
                "COMPENSATION</b></p>"
            ),
            "ADVISORY VOTE ON NAMED EXECUTIVE OFFICER COMPENSATION",
        ),
        # THG: 로마 숫자 헤딩 다음 굵은 제목
        (
            (
                "<p><b>ITEM II</b></p><p><b>ADVISORY APPROVAL OF THE COMPANY’S EXECUTIVE "
                "COMPENSATION</b></p>"
            ),
            None,
        ),
        # CEG: 헤딩 표 바로 뒤 같은 번호 줄은 새 헤딩으로 쪼개지 않는다
        (
            (
                "<table><tr><td><b>Proposal 2: Say-On-Pay: Advisory Vote on Executive Compensation"
                "</b></td></tr></table><p>Proposal 2:</p><p>Say-On-Pay: Advisory Vote on</p>"
                "<p>Executive Compensation</p>"
            ),
            "Say-On-Pay: Advisory Vote on Executive Compensation",
        ),
    ],
)
def test_proposal_heading_layouts_give_one_say_on_pay(head: str, title: str | None) -> None:
    sop, _ = _sop(head + BODY + NEXT)
    assert len(sop) == 1 and sop[0].proposal_number != ""
    assert title is None or sop[0].title == title


@pytest.mark.parametrize(
    "html",
    [
        "<p>PROPOSAL 4</p><p>We describe the plan below in detail, and it is long.</p>",
        T_ROW.format("Item 1", "Election of 13 director nominees. The Board believes so."),
    ],
)
def test_number_line_without_title_is_not_a_heading(html: str) -> None:
    assert not [s for s in parse_def14a(html).sections if s.key.startswith("PROP-")]


def test_split_heading_join_and_shareholder_comp_proposal_stay_out_of_say_on_pay() -> None:
    html = (
        "<p><b>PROPOSAL 2 — APPROVAL OF THE 2026 EQUITY INCENTIVE PLAN</b></p>"
        "<p><b>Executive Compensation Considerations</b></p><p>The plan covers awards.</p>"
        "<p><b>PROPOSAL NO. 3: ADVISORY VOTE TO APPROVE NAMED EXECUTIVE OFFICER COMPENSATION</b>"
        "</p>" + BODY + "<p><b>PROPOSAL NO. 5: IMPROVE EXECUTIVE COMPENSATION PROGRAM</b></p>"
        "<p>The proponent has submitted the following proposal under Rule 14a-8.</p>" + NEXT
    )
    kinds = {a.proposal_number: a.extracted_facts["proposal_kind"] for a in _sop(html)[1].agendas}
    assert kinds["2"] == "equity_plan" and kinds["3"] == "say_on_pay"
    assert kinds["5"] == "shareholder_proposal"  # 1754301


def test_unnumbered_say_on_pay_from_resolution_with_number_from_summary() -> None:
    # TMUS·PRU: 안건 헤딩이 그림이라 결의문만 있다. 번호는 요약표의 번호 언급 하나에서
    html = (
        T_ROW.format("ITEM 3 – ADVISORY VOTE TO APPROVE NAMED EXECUTIVE OFFICER COMPENSATION", "30")
        + "<p><b>Proposal 2: Ratification of Auditors</b></p><p>Ratify Synth LLP.</p>"
        "<p><b>Table of Contents</b></p>"
        "<p>The Board recommends a vote AGAINST the shareholder proposal on board chair.</p>"
        "<p>RESOLVED, that the stockholders of Synth Co., Inc. (the “Company”) approve, on an "
        "advisory basis, the compensation of the Company’s named executive officers.</p>"
    )
    rec = (
        "<p>Our Board of Directors recommends a vote FOR the advisory resolution to approve the "
        "compensation of our named executive officers.</p>"
    )
    for page, expected in ((html + rec, "for"), (html, None)):
        sop, _ = _sop(page)
        assert len(sop) == 1
        a = sop[0]
        assert a.proposal_number == "3"
        assert a.title == "ADVISORY VOTE TO APPROVE NAMED EXECUTIVE OFFICER COMPENSATION"
        # 같은 섹션의 다른 안건 AGAINST 권고는 쓰지 않는다 (PRU)
        assert (a.management_rec.value if a.management_rec else None) == expected
        anchor = a.extracted_facts["say_on_pay_anchor"]
        assert anchor["sentence"].startswith("RESOLVED") and a.source_doc_ids == [anchor["doc_id"]]


def test_unnumbered_say_on_pay_without_unique_number_leaves_number_empty() -> None:
    # TRV·V·ABBV형: 결의문 없이 권고 문장만, 번호 언급이 둘로 갈린다
    html = (
        "<p>Proposal 2 – Advisory vote to approve executive compensation</p>"
        "<p>see Item 3 - Advisory approval of executive compensation</p>"
        "<p><b>Executive Officers</b></p><p>The board unanimously recommends a vote FOR the "
        "approval, on an advisory basis, of the compensation of our named executive officers.</p>"
    )
    sop, res = _sop(html)
    assert len(sop) == 1 and sop[0].proposal_number == ""
    assert any("번호 미확인" in w for w in res.warnings)


@pytest.mark.parametrize(
    "body",
    [
        (
            "<p>The Board recommends a vote FOR an advisory vote on executive compensation every "
            "ONE year.</p>"
        ),  # THG 빈도 권고
        (
            "<p>RESOLVED, that the shareholders approve, on an advisory basis, holding the "
            "say-on-pay vote at a frequency of every one year.</p>"
        ),
        (
            "<p>RESOLVED: Shareholders request a policy on executive compensation. The proponent "
            "submitted this.</p><p>The Board recommends a vote AGAINST this shareholder proposal on "
            "executive compensation.</p>"
        ),
        (
            "<p>RESOLVED, that the stockholders approve, on an advisory basis, the Executive "
            "Compensation Plan.</p>"
        ),
    ],
)
def test_fallback_skips_frequency_shareholder_and_plan(body: str) -> None:
    assert not _sop("<p><b>Notice</b></p>" + body)[0]
