"""이슈 #14: 15곳(+108곳 점검) 실원문에서 찾은 겸직·출석·독립성·위원회 누락 회귀 테스트.

문장·칸 글자는 각 DEF 14A 원문 그대로이고(가운데 일부는 …), 표 구조만 짧게 줄였다.
표는 행마다 문자열 하나, 칸은 '¶'로 나눈다.
"""

from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors


def _doc(names: list[str], body: str):
    rows = "".join(f"<tr><td>{n}</td><td></td></tr>" for n in names)
    head = "<p><b>Election of Directors</b></p><table><tr><th>Nominee</th><th>Independent</th></tr>"
    return extract_directors(parse_def14a(f"{head}{rows}</table>{body}"))


def _t(*rows: str) -> str:
    cells = ("".join(f"<td>{c}</td>" for c in r.split("¶")) for r in rows)
    return "<table>" + "".join(f"<tr>{c}</tr>" for c in cells) + "</table>"


def _p(head: str, text: str) -> str:
    return f"<p><b>{head}</b></p><p>{text}</p>"


def test_attendance_percent_word_heading_and_average() -> None:
    """AMD·LLY '75 percent', ORCL 일괄 문장이 굵은 소제목, WFC 평균 출석률(이사별 값 아님)."""
    for body in (
        _p(
            "Board Meetings and Attendance",
            "The Board held seven meetings during 2025 and all members of the Board attended at "
            "least 75 percent of the meetings of the Board and Board committees on which they served.",
        ),
        _p(
            "Each director attended at least 75% of all Board and applicable committee meetings in "
            "fiscal 2025",
            "Board members are also expected to attend our annual meeting of stockholders.",
        ),
    ):
        assert [d.attendance_below_75 for d in _doc(["Ann Bee", "Bo Kim"], body).directors] == [
            False,
            False,
        ]
    avg = _p(
        "Board Meetings",
        "Attendance by our Board’s current directors at meetings of our Board and its committees "
        "averaged more than 98% during 2025.",
    )
    assert _doc(["Ann Bee", "Bo Kim"], avg).get("Bo Kim").attendance_below_75 is None


def test_bio_table_one_director_per_row() -> None:
    """AAPL: 한 표에 행마다 바이오 상자, 'Other Public Company Boards: Current: …', 이름 칸 위원회."""
    body = _t(
        "Art Levinson Chair of the Board Director since 2000 People and Compensation Committee¶¶"
        "Dr. Levinson … Other Public Company Boards: None",
        "Tim Cook Chief Executive Officer Director since 2011¶¶"
        "Mr. Cook … Other Public Company Boards: Current: NIKE, Inc.",
    ) + _t(
        "Andrea Jung Director since 2008 Nominating Committee People and Compensation Committee "
        "(Chair)¶¶Other Public Company Boards: Current: Amgen Inc.; Chevron Corporation Within "
        "Last Five Years: Virgin Galactic Holdings, Inc.",
        "Alex Gorsky Director since 2021 Nominating Committee¶¶"
        "Other Public Company Boards: Within Last Five Years: Johnson &amp; Johnson",
    )
    names = ["Art Levinson", "Tim Cook", "Andrea Jung", "Alex Gorsky"]
    lev, cook, jung, gorsky = (_doc(names, body).get(n) for n in names)
    assert (lev.outside_boards, cook.outside_board_names) == (0, ["NIKE, Inc."])
    assert cook.sources["outside_boards"].doc_id.endswith("TABLE-2")
    assert jung.outside_board_names == ["Amgen Inc.", "Chevron Corporation"]  # 값은 Austin 칸
    assert gorsky.outside_boards is None  # 지난 5년 이사직만 있다
    assert lev.committees == ["People and Compensation"] and "committees" not in cook.sources
    assert jung.committees == ["Nominating", "People and Compensation"]
    assert jung.committee_chairs == ["People and Compensation"]


def test_label_row_then_bullet_rows() -> None:
    """MU: 'Other Current Public Company Directorships' 한 칸 행 다음 '•' 행들, 이름 칸 'Committees …'."""
    gomo = _t(
        "Steven J. Gomo Independent Age | 73 Director Since | 2018 Committees Audit, Finance "
        "(Chair)¶Professional Experience",
        "•¶Executive Vice President, Finance and Chief Financial Officer",
        "Other Current Public Company Directorships",
        "•¶Nutanix, Inc.",
        "•¶Enphase Energy, Inc.",
        "Board Skills, Qualifications, and Expertise",
    )
    liu = _t(
        "T. Mark Liu Independent Age | 71 Director Since | 2025¶Professional Experience",
        "Other Current Public Company Directorships",
        "•¶None",
    )
    ex = _doc(["Steven J. Gomo", "T. Mark Liu"], gomo + liu)
    g = ex.get("Steven J. Gomo")
    assert g.outside_board_names == ["Nutanix, Inc.", "Enphase Energy, Inc."]
    assert g.committees == ["Audit", "Finance"] and g.committee_chairs == ["Finance"]
    assert g.is_independent is True and ex.get("T. Mark Liu").outside_boards == 0


def test_bullet_labels_without_colon() -> None:
    """WFC·WELL: 콜론 없는 'Other Current …' 라벨 뒤 '•' 목록(다음 라벨 앞까지), 'Board Committees' 행.
    WDAY: 'Current' 없는 '•' 목록은 끝난 이사직(기간)이 섞여 읽지 않는다."""
    craver = _t(
        "¶Theodore F. Craver, Jr. Independent",
        "Board Committees",
        "Audit Committee (Chair), Finance Committee, Governance &amp; Nominating Committee",
        "Age 74 Director Since January 2018 Other Current Public Company Directorships •Duke Energy "
        "Corporation (Independent Chair, corporate governance committee chair; compensation and "
        "people development committee) Prior Public Company Directorships •Edison International "
        "•Health Net, Inc. Other Leadership Service •Member, advisory board¶Qualifications That "
        "Benefit Our Board •Risk management experience",
    )
    black = _t(
        "¶Steven D. Black Lead Independent Director",
        "Age 73 Director Since April 2020 Prior Public Company Directorships •Nasdaq, Inc.",
    )
    bacon = _t(
        "Kenneth J. Bacon, Chair &amp; Independent Director",
        "¶Other Current Public Company Boards •Arbor Realty Trust, Inc. •Comcast Corporation "
        "(Governance and Corporate Responsibility Committee Chair)¶Former Public Company Boards "
        "•Ally Financial Inc.",
    )
    mitra = _t(
        "Shankh Mitra, Chief Executive Officer",
        "¶Other Current Public Company Boards •Public Storage (Non-executive Chair of the Board)",
    )
    bogan = _t(
        "Thomas F. Bogan",
        "Other Public Company Boards • CS Disco, Inc. (since March 2025) • Citrix Systems, Inc. "
        "(2003 to 2016)",
    )
    names = ["Theodore F. Craver, Jr.", "Steven D. Black", "Kenneth J. Bacon", "Shankh Mitra"]
    ex = _doc([*names, "Thomas F. Bogan"], craver + black + bacon + mitra + bogan)
    c, b, k, m = (ex.get(n) for n in names)
    assert c.outside_board_names == ["Duke Energy Corporation"]
    assert c.committees == ["Audit", "Finance", "Governance & Nominating"]
    assert c.committee_chairs == ["Audit"] and b.outside_boards is None
    assert k.outside_board_names == ["Arbor Realty Trust, Inc.", "Comcast Corporation"]
    assert k.is_independent is True
    assert m.outside_board_names == ["Public Storage"]  # 글머리표 항목 하나 = 1곳
    assert ex.get("Thomas F. Bogan").outside_boards is None


def test_bio_name_cell_independent_director() -> None:
    """MRVL: 바이오 상자 이름 칸 'Brad W. Buss Lead Independent Director Age: 62'."""
    body = _t(
        "\u200b¶Brad W. Buss Lead Independent Director Age: 62 Director Since: 2018¶"
        "Brad W. Buss has served as a director since July 2018."
    ) + _t("Matthew J. Murphy Chairman and CEO Age: 52 Director Since: 2016¶Mr. Murphy")
    ex = _doc(["Brad W. Buss", "Matthew J. Murphy"], body)
    assert ex.get("Brad W. Buss").is_independent is True
    assert ex.get("Matthew J. Murphy").is_independent is None


def test_independence_names_after_mmes_messrs() -> None:
    """PANW: 'each of Mmes. …, and each of Messrs. …' + 'independent judgment' 문구가 함께 든 문장."""
    para = (
        "Our Board has undertaken a review of the independence of each of our directors. Based on "
        "information provided by each director concerning his or her background, employment, and "
        "affiliations, our Board has determined that each of Mmes. Bawa and Gayle, and each of "
        "Messrs. Eschenbach do not have a material relationship with our Company, either directly "
        "or indirectly, that would interfere with the exercise of independent judgment in "
        "carrying out the responsibilities of a director and that each of these directors is "
        "“independent” as that term is defined under the applicable rules and regulations of the "
        "SEC and Nasdaq listing standards."
    )
    names = ["Helene D. Gayle", "Aparna Bawa", "Carl Eschenbach", "Nikesh Arora"]
    ex = _doc(names, _p("Director Independence", para))
    assert [ex.get(n).is_independent for n in names] == [True, True, True, None]


def test_named_director_is_not_independent() -> None:
    """TMO: 표 안 문단 'Mr. Casper is not an independent director …', '… determined he is not
    independent' (그 문장에 나온 이사 한 명)."""
    cell = (
        "Independence determinations After a review of all relevant transactions and "
        "relationships, the Board has determined that of all our directors, 10 qualify as "
        "independent directors. Mr. Casper is not an independent director because he is "
        "currently the CEO of the Company. As a result of Dr. Jacks’ greater than 10% equity "
        "ownership of Dragonfly Therapeutics, Inc. (Dragonfly), the Board determined he is not "
        "independent under the Company’s Corporate Governance Guidelines."
    )
    names = ["Marc N. Casper", "Tyler Jacks", "Nelson J. Chai"]
    ex = _doc(names, _p("Corporate Governance", "") + _t(f"{cell}¶"))
    assert [ex.get(n).is_independent for n in names] == [False, False, None]
    assert ex.get("Tyler Jacks").sources["is_independent"].doc_id.endswith("TABLE-1")


def test_unsafe_board_values_stay_unknown() -> None:
    """W: 한 표 바이오 상자 둘 중 로스터와 표기가 다른 'Harry A. "Hal" Lawton' 값은 Naylor 것이 아니고,
    값 뒤에 바이오 문장이 붙으면 모름. HWM '▪' 목록. ALB 끝난 이사직(2018 – 2022)이 섞이면 모름.
    OMC 이름 칸 'Chair of the Finance Committee and Member of …'는 위원회 목록이 아니다."""
    body = (
        _t(
            '¶Harry A. "Hal" Lawton Independent Director Director Since: 2025 ‖ Age: 52 '
            "Committees •None Other current public company boards •Tractor Supply Company",
            "¶Jeffrey Naylor Independent Director Director Since: 2018 ‖ Age: 67 Committees •Audit "
            "Other current public company boards •Dollar Tree Inc.",
        )
        + _t(
            "Jeremy King",
            "Other public company boards: None Mr. King has served as a member of our Board since "
            "August 2021. From 2019 to 2023, he served as Chief Technology Officer of Pinterest.",
        )
        + _t(
            "JOHN C. PLANT",
            "Other Public Company Boards: ▪ Jabil Circuit Corporation ▪ Masco Corporation",
        )
        + _t(
            "M. LAUREN BRLAS Ms. Brlas retired from the Newmont Mining Corporation.",
            "Other Public Company Directorships: •Autoliv, Inc. (a developer of airbags), 2020 – "
            "current •Exelon Corporation (an energy provider), 2018 – 2022",
        )
        + _t(
            "Michelle T. Collins is a former Vice Chair for Deloitte &amp; Touche LLP.",
            "Other Public Company Directorships: •Owens Corning (a manufacturer), 2024 - present "
            "•Deluxe Corp. (a payments and data company), 2025 - present",
        )
        + _t(
            "Deborah J. Kissire Age 68 Director since 2016 Chair of the Finance Committee and "
            "Member of the Audit Committee"
        )
    )
    names = ["Hal Lawton", "Jeffrey Naylor", "Jeremy King", "JOHN C. PLANT", "M. Lauren Brlas"]
    ex = _doc([*names, "Michelle T. Collins", "Deborah J. Kissire"], body)
    lawton, naylor, king, plant, brlas = (ex.get(n) for n in names)
    assert naylor.outside_board_names == ["Dollar Tree Inc."] and lawton.outside_boards is None
    assert king.outside_boards is None and brlas.outside_boards is None
    assert plant.outside_board_names == ["Jabil Circuit Corporation", "Masco Corporation"]
    assert ex.get("Michelle T. Collins").outside_boards == 2
    assert "committees" not in ex.get("Deborah J. Kissire").sources


def test_label_paragraph_then_one_bullet_tables() -> None:
    """TMO: 'Other current directorships:' 라벨은 문단, 값은 글머리표 하나짜리 작은 표들로 따로.
    이사는 라벨 뒤 'Director qualifications' 문단의 'Mr. Casper'. 지난 이사직 표는 세지 않는다."""

    def bullets(*vals: str) -> str:
        return "".join(_t(f"•¶¶{v}") for v in vals)

    body = (
        "<p>Professional highlights</p>"
        + bullets("Chairman and CEO (March 2026 - Present)")
        + "<p>Other current directorships:</p>"
        + bullets("None")
        + "<p>Previously held directorships:</p>"
        + bullets("Synopsys, Inc.", "U.S. Bancorp")
        + "<p>Director qualifications</p>"
        + "<p>Mr. Casper currently serves as the Chief Executive Officer of the Company, and over "
        "the course of his long-standing tenure with the Company, he served in various other "
        "senior level management roles.</p>"
        + "<p>Professional highlights</p>"
        + bullets("Pall Corporation")
        + "<p>Other current directorships:</p>"
        + bullets("DuPont de Nemours Inc.", "Flowserve Corporation")
        + "<p>Previously held directorships:</p>"
        + bullets("Ametek, Inc.")
        + "<p>Director qualifications</p>"
        + "<p>Ms. Chandy previously served as President of the Industrial Division of Pall "
        "Corporation, a leading supplier of filtration, separation and purification "
        "technologies.</p>"
        + "<p>Professional highlights</p>"
        + bullets("Chief Executive Officer (2025 - Present)")
        + "<p>Other current directorships:</p>"
        + bullets(
            "Franklin Resources, Inc., and director or trustee of certain funds registered as "
            "investment companies managed or advised by subsidiaries of Franklin Resources(1)"
        )
        + "<p>Director qualifications</p>"
        + "<p>Ms. Johnson currently serves as Chief Executive Officer of Franklin Resources, Inc., "
        "a publicly traded global investment management company.</p>"
    )
    names = ["Marc N. Casper", "Ruby R. Chandy", "Jennifer M. Johnson"]
    ex = _doc(names, body)
    casper, chandy, johnson = (ex.get(n) for n in names)
    assert casper.outside_boards == 0
    assert chandy.outside_board_names == ["DuPont de Nemours Inc.", "Flowserve Corporation"]
    assert chandy.sources["outside_boards"].doc_id.startswith("SEC-")
    # 회사 + 펀드 이사·수탁자 겸임 — 펀드(등록 투자회사)는 상장사 이사직이 아니다 (#14 확정 라벨 1)
    assert johnson.outside_board_names == ["Franklin Resources, Inc."]
    assert johnson.sources["outside_boards"].doc_id.startswith("SEC-")


def test_board_blob_split_by_director_of_mentions() -> None:
    """AMZN: 줄바꿈(<br>)이 사라진 'Honeywell International Royal Philips'는 같은 바이오 상자의
    'director of …' 언급으로 하나로만 나뉠 때만 2곳. 언급이 없으면 그대로 모름."""
    bio = (
        "Indra K. Nooyi Former Chair and CEO of PepsiCo, Inc.¶Other Experience and Qualifications "
        "• Director of Honeywell International Inc. since January 2026; director of Royal Philips "
        "since May 2021; director of Schlumberger Limited from April 2015 to April 2020"
    )
    row = "Age: 70¶Board committees: Audit (Chair)¶Other current public company boards: "
    ex = _doc(["Indra K. Nooyi"], _t(bio, row + "Honeywell International Royal Philips"))
    assert ex.get("Indra K. Nooyi").outside_board_names == [
        "Honeywell International",
        "Royal Philips",
    ]
    assert ex.get("Indra K. Nooyi").sources["outside_boards"].doc_id.startswith("SEC-")
    bare = _t(
        "Indra K. Nooyi Former Chair and CEO of PepsiCo, Inc.", row + "Honeywell Royal Philips"
    )
    assert _doc(["Indra K. Nooyi"], bare).get("Indra K. Nooyi").outside_boards is None


def _comp_doc(committee_table: str, body: str):
    names = ["Ann Bee", "Bo Kim"]
    return names, extract_directors(
        parse_def14a(
            "<p><b>Election of Directors</b></p>"
            + _t("Name¶Independent¶Committees", *committee_table.split("|"))
            + body
        )
    )


def test_comp_committee_by_filing_evidence_only() -> None:
    """NVDA 약어 정의 표 'CC', WFC 'Compensation Committee Interlocks' 단락의 'members of the HRC'.
    근거가 없으면 'Human Resources'는 보수위원회가 아니다."""
    table = "Ann Bee¶Yes¶CC Chairperson|Bo Kim¶Yes¶AC, CC"
    _, ex = _comp_doc(table, _t("CC¶Compensation Committee of the Board"))
    facts = ex.get("Ann Bee").to_extracted_facts()
    assert facts["is_comp_committee_chair"] is True
    assert facts["fact_sources"]["comp_committees"]["doc_id"].startswith("SEC-")
    assert ex.get("Bo Kim").to_extracted_facts()["is_comp_committee_chair"] is False

    table = "Ann Bee¶Yes¶Human Resources (Chair), Audit|Bo Kim¶Yes¶Audit (Chair)"
    hrc = _p("Board Structure", "The Human Resources Committee (HRC) approved CEO pay.") + _p(
        "Compensation Committee Interlocks and Insider Participation",
        "In 2025, Ann Bee and Bo Kim served as members of the HRC.",
    )
    _, ex = _comp_doc(table, hrc)
    assert ex.get("Ann Bee").to_extracted_facts()["is_comp_committee_chair"] is True
    _, ex = _comp_doc(table, _p("Board Structure", "The Human Resources Committee (HRC) met."))
    assert ex.get("Ann Bee").to_extracted_facts()["is_comp_committee_chair"] is False


def test_committee_matrix_abbreviation_column() -> None:
    """MRVL: 위원회 표 'ECC' 열은 원문 정의 '(the “ECC”)'가 있을 때 위원회 열 (Chair → 위원장)."""
    body = _p(
        "Corporate Governance Guidelines",
        "The Audit Committee of the Board (the “Audit Committee”), Executive Compensation "
        "Committee of the Board (the “ECC”) and N&amp;G Committee must consist solely of "
        "independent directors.",
    ) + (
        "<p><b>Committees of Our Board</b></p>"
        + _t("NAME¶AUDIT¶ECC", "Ann Bee¶Member¶Chair", "Bo Kim¶Chair¶—")
    )
    ex = _doc(["Ann Bee", "Bo Kim"], body)
    bee = ex.get("Ann Bee")
    assert bee.committees == ["AUDIT", "ECC"] and bee.committee_chairs == ["ECC"]
    assert bee.to_extracted_facts()["is_comp_committee_chair"] is True
    assert ex.get("Bo Kim").to_extracted_facts()["is_comp_committee_member"] is False
