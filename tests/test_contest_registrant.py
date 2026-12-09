"""위임장 경쟁 서식(DFAN14A 등) 표지 Registrant가 다른 회사면 경쟁에서 제외 (LLY → Centessa 인수 오탐)."""

from kic_proxy_agent.ingest.edgar_filings import CompanyFilings
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider, contest_registrant, same_company

LLY_DFAN = (
    b"<p>Filed by the Registrant &#9744; Filed by a Party other than the Registrant &#9746;</p>"
    b"<p>CENTESSA PHARMACEUTICALS PLC</p>"
    b"<p>(Name of Registrant as Specified in its Charter)</p>"
    b"<p>ELI LILLY AND COMPANY</p>"
    b"<p>(Name of Person(s) Filing Proxy Statement, if other than the Registrant)</p>"
)
OWN_DFAN = LLY_DFAN.replace(b"CENTESSA PHARMACEUTICALS PLC", b"Eli Lilly and Company")


def test_registrant_name_and_company_match() -> None:
    assert contest_registrant(LLY_DFAN) == "CENTESSA PHARMACEUTICALS PLC"
    assert contest_registrant(b"<p>no cover</p>") is None
    assert same_company("ELI LILLY AND COMPANY", "ELI LILLY & Co")
    assert not same_company("CENTESSA PHARMACEUTICALS PLC", "ELI LILLY & Co")


class _Client:
    def __init__(self, body: bytes | None) -> None:
        self.body = body

    def get(self, url: str, **_: object) -> bytes:
        if self.body is None:
            raise OSError("offline")
        return self.body


def _company() -> CompanyFilings:
    recent = {
        "form": ["DEF 14A", "DFAN14A"],
        "accessionNumber": ["0000059478-26-000020", "0001193125-26-133360"],
        "filingDate": ["2026-03-20", "2026-03-31"],
        "primaryDocument": ["def14a.htm", "d111268ddfan14a.htm"],
    }
    return CompanyFilings(
        cik="0000059478",
        name="ELI LILLY & Co",
        tickers=["LLY"],
        filings=[],
        submissions={"filings": {"recent": recent}},
    )


def _forms(body: bytes | None) -> list[str]:
    p = EdgarSecProvider(_Client(body))  # type: ignore[arg-type]
    subs = p._own_contest_submissions(_company(), "MTG-1")
    return subs["filings"]["recent"]["form"]


def test_other_registrant_contest_filing_dropped_with_warning() -> None:
    p = EdgarSecProvider(_Client(LLY_DFAN))  # type: ignore[arg-type]
    subs = p._own_contest_submissions(_company(), "MTG-1")
    assert subs["filings"]["recent"]["form"] == ["DEF 14A"]
    assert subs["filings"]["recent"]["filingDate"] == ["2026-03-20"]
    assert "Centessa".upper() in p.agenda_warnings["MTG-1"][0]


def test_own_or_unreadable_contest_filing_kept() -> None:
    assert _forms(OWN_DFAN) == ["DEF 14A", "DFAN14A"]
    assert _forms(None) == ["DEF 14A", "DFAN14A"]  # 원문을 못 읽으면 위험 쪽(경쟁 유지)


def test_registrant_label_wrapped_over_two_lines() -> None:
    """#150 실원문(CSCO→Splunk·OC→Masonite DFAN14A): '(Name of' 다음 줄에 'Registrant as Specified'."""
    body = (
        b"<p>Filed by the Registrant &#9744;</p><p>MASONITE INTERNATIONAL CORP</p>"
        b"<p>(Name of<br>Registrant as Specified In Its Charter)</p>"
        b"<p>OWENS CORNING</p><p>(Name of Person(s) Filing Proxy Statement,"
        b" if other than the Registrant)</p>"
    )
    assert contest_registrant(body) == "MASONITE INTERNATIONAL CORP"
    inline = b"<div>Splunk Inc. (Name of</div><div>Registrant as Specified in its Charter)</div>"
    assert contest_registrant(inline) == "Splunk Inc."
