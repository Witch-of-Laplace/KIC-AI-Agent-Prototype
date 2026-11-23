"""이슈 #4: 실데이터 수집 모델 검증 테스트."""

import pytest
from pydantic import ValidationError

from kic_proxy_agent.schemas import (
    AgendaType,
    FilingMetadata,
    FormType,
    HoldingRecord,
    MeetingVoteResult,
    NpxVoteRecord,
    VoteChoice,
    normalize_cik,
)

SHA = "a" * 64


def _filing(**overrides: object) -> FilingMetadata:
    data: dict[str, object] = {
        "cik": "320193",
        "accession_number": "0001193125-26-012345",
        "form_type": "DEF 14A",
        "filing_date": "2026-01-10",
        "primary_document": "d123456ddef14a.htm",
        "source_url": "https://www.sec.gov/Archives/edgar/data/320193/000119312526012345/d123456ddef14a.htm",
        "sha256_hash": SHA.upper(),
    }
    data.update(overrides)
    return FilingMetadata(**data)


# --- normalize_cik ---------------------------------------------------------


def test_normalize_cik_pads_to_10_digits() -> None:
    assert normalize_cik("320193") == "0000320193"
    assert normalize_cik("CIK0000320193") == "0000320193"


@pytest.mark.parametrize("bad", ["", "abc", "12345678901"])
def test_normalize_cik_rejects_bad_values(bad: str) -> None:
    with pytest.raises(ValueError):
        normalize_cik(bad)


# --- FilingMetadata --------------------------------------------------------


def test_filing_metadata_normalizes_fields() -> None:
    f = _filing()
    assert f.cik == "0000320193"
    assert f.form_type is FormType.DEF_14A
    assert f.sha256_hash == SHA


@pytest.mark.parametrize(
    "overrides",
    [
        {"accession_number": "000119312526012345"},
        {"form_type": "10-K"},
        {"filing_date": "2026/01/10"},
        {"source_url": "https://example.com/doc.htm"},
        {"sha256_hash": "xyz"},
    ],
)
def test_filing_metadata_rejects_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _filing(**overrides)


# --- HoldingRecord ---------------------------------------------------------


def test_holding_record_valid() -> None:
    h = HoldingRecord(
        cusip="037833100",
        issuer_name="APPLE INC",
        ticker="AAPL",
        cik="320193",
        value_usd_thousands=1_000_000.0,
        weight_bps=350.0,
        report_period="2026-09-30",
    )
    assert h.cik == "0000320193"


@pytest.mark.parametrize(
    "overrides",
    [{"cusip": "12345"}, {"weight_bps": -1.0}, {"weight_bps": 10_001.0}, {"report_period": "Q3"}],
)
def test_holding_record_rejects_invalid(overrides: dict[str, object]) -> None:
    data: dict[str, object] = {
        "cusip": "037833100",
        "issuer_name": "APPLE INC",
        "value_usd_thousands": 1.0,
        "weight_bps": 1.0,
        "report_period": "2026-09-30",
    }
    data.update(overrides)
    with pytest.raises(ValidationError):
        HoldingRecord(**data)


# --- NpxVoteRecord ---------------------------------------------------------


def test_npx_vote_against_management_flag() -> None:
    against = NpxVoteRecord(
        issuer_name="X CORP",
        meeting_date="2025-05-01",
        proposal_desc="Advisory vote to approve executive compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        management_rec=VoteChoice.FOR,
        kic_vote=VoteChoice.AGAINST,
        filing_year=2025,
    )
    assert against.against_management is True

    no_rec = against.model_copy(update={"management_rec": None})
    assert no_rec.against_management is False


def test_npx_vote_rejects_bad_date() -> None:
    with pytest.raises(ValidationError):
        NpxVoteRecord(
            issuer_name="X CORP",
            meeting_date="May 1, 2025",
            proposal_desc="Say on pay",
            agenda_type=AgendaType.SAY_ON_PAY,
            kic_vote=VoteChoice.FOR,
            filing_year=2025,
        )


# --- MeetingVoteResult -----------------------------------------------------


def test_meeting_vote_result_support_pct() -> None:
    r = MeetingVoteResult(
        cik="320193",
        meeting_date="2025-02-25",
        agenda_type=AgendaType.SAY_ON_PAY,
        proposal_desc="Say on pay",
        votes_for=700,
        votes_against=250,
        abstentions=50,
        broker_non_votes=1000,
    )
    assert r.support_pct() == pytest.approx(73.68, abs=0.01)
    assert r.support_pct(include_abstentions=True) == 70.0


def test_meeting_vote_result_zero_votes() -> None:
    r = MeetingVoteResult(
        cik="1",
        meeting_date="2025-02-25",
        agenda_type=AgendaType.SAY_ON_PAY,
        proposal_desc="Say on pay",
        votes_for=0,
        votes_against=0,
    )
    assert r.support_pct() is None
