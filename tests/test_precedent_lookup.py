"""이슈 #19: 작년 KIC N-PX 투표 선례 + rules.yaml 조항 조회 (L1 → L2 → L3)."""

from __future__ import annotations

import json
from pathlib import Path

from kic_proxy_agent.engine.precedent_lookup import (
    PRIOR_WINDOW_DAYS,
    load_npx_records,
    lookup_precedents,
    npx_precedents,
    prior_votes_for_bundle,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import (
    AgendaType,
    NpxVoteRecord,
    PrecedentStatus,
    VoteChoice,
)
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

CIK = "0000320193"


def _npx(
    meeting_date: str,
    vote: VoteChoice = VoteChoice.AGAINST,
    *,
    cik: str | None = CIK,
    agenda_type: AgendaType = AgendaType.SAY_ON_PAY,
    section: str = "proxyTable[1]",
    accession: str = "0001441689-25-000007",
) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name="APPLE INC.",
        cik=cik,
        meeting_date=meeting_date,
        proposal_desc="Advisory vote on executive compensation",
        agenda_type=agenda_type,
        management_rec=VoteChoice.FOR,
        kic_vote=vote,
        filing_year=int(meeting_date[:4]),
        source_accession_number=accession,
        source_section=section,
    )


def test_latest_prior_meeting_only_and_no_same_day_leak() -> None:
    records = [
        _npx("2024-02-28", VoteChoice.FOR, section="proxyTable[0]"),
        _npx("2025-02-25", VoteChoice.AGAINST, section="proxyTable[5]"),
        _npx("2026-02-24", VoteChoice.FOR, section="proxyTable[9]"),  # 당해 = 정답, 누수 금지
    ]
    precs = npx_precedents(
        records, cik="320193", agenda_type=AgendaType.SAY_ON_PAY, before="2026-02-24"
    )
    assert [p.vote for p in precs] == [VoteChoice.AGAINST]
    p = precs[0]
    assert p.company_cik == CIK and p.year == 2025
    assert p.evidence_ids == ["0001441689-25-000007#proxyTable[5]"]
    assert p.precedent_id == "NPX-0001441689-25-000007-proxyTable[5]"


def test_npx_precedent_without_reason_is_candidate_not_confirmed() -> None:
    precs = npx_precedents(
        [_npx("2025-02-25")], cik=CIK, agenda_type=AgendaType.SAY_ON_PAY, before="2026-02-24"
    )
    assert precs[0].status is PrecedentStatus.CANDIDATE
    assert precs[0].rationale == ""


def test_filters_agenda_type_cik_and_window() -> None:
    records = [
        _npx("2025-02-25", agenda_type=AgendaType.DIRECTOR_ELECTION),
        _npx("2025-02-25", cik="0000789019"),
        _npx("2025-02-25", cik=None),
        _npx("2023-01-01"),  # 548일 밖
    ]
    precs = npx_precedents(records, cik=CIK, agenda_type=AgendaType.SAY_ON_PAY, before="2026-02-24")
    assert precs == []
    assert PRIOR_WINDOW_DAYS == 548


def test_same_meeting_multiple_rows_kept_in_order() -> None:
    records = [
        _npx("2025-02-25", agenda_type=AgendaType.DIRECTOR_ELECTION, section="proxyTable[2]"),
        _npx("2025-02-25", agenda_type=AgendaType.DIRECTOR_ELECTION, section="proxyTable[1]"),
    ]
    precs = npx_precedents(
        records, cik=CIK, agenda_type=AgendaType.DIRECTOR_ELECTION, before="2026-02-24"
    )
    assert [p.evidence_ids[0].split("#")[1] for p in precs] == ["proxyTable[1]", "proxyTable[2]"]


def test_lookup_orders_l1_precedent_then_rules_by_level() -> None:
    result = lookup_precedents(
        [_npx("2025-02-25")],
        RuleEngine(),
        cik=CIK,
        agenda_type=AgendaType.SAY_ON_PAY,
        meeting_date="2026-02-24",
    )
    assert len(result.precedents) == 1
    levels = [c["level"] for c in result.clauses]
    assert levels == sorted(levels)
    assert {"L1-COMP-01", "L2-COMP-01"} <= {c["rule_id"] for c in result.clauses}
    assert result.warnings == ["선례 1건 모두 사유 없음 — 후보(candidate)로만 조회, 확정 아님"]


def test_lookup_without_precedent_warns() -> None:
    result = lookup_precedents(
        [], RuleEngine(), cik=CIK, agenda_type=AgendaType.SAY_ON_PAY, meeting_date="2026-02-24"
    )
    assert result.precedents == []
    assert result.warnings == ["작년(548일 이내) 같은 안건 유형 KIC N-PX 투표 없음"]


def test_load_npx_records_reads_cache_files(tmp_path: Path) -> None:
    for year, date in ((2024, "2024-02-28"), (2025, "2025-02-25")):
        rec = _npx(date).model_dump(mode="json")
        (tmp_path / f"npx_{year}.json").write_text(
            json.dumps({"records": [rec], "unmatched": []}), encoding="utf-8"
        )
    (tmp_path / "13f_2025-03-31.json").write_text("{}", encoding="utf-8")
    assert [r.meeting_date for r in load_npx_records(tmp_path)] == ["2024-02-28", "2025-02-25"]


def test_cli_precedents_queries_every_target(tmp_path: Path, capsys) -> None:
    from kic_proxy_agent.ingest.__main__ import main

    rec = _npx("2025-02-25").model_dump(mode="json")
    (tmp_path / "npx_2025.json").write_text(json.dumps({"records": [rec]}), encoding="utf-8")
    csv_path = tmp_path / "targets.csv"
    csv_path.write_text(
        "cik,ticker,year,meeting_date\n0000320193,AAPL,2026,2026-02-24\n"
        "0000789019,MSFT,2026,2025-12-05\n",
        encoding="utf-8",
    )
    assert main(["precedents", str(csv_path), "--npx-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "0001441689-25-000007#proxyTable[1]" in out
    assert "조회 2/2곳 · 작년 선례 있음 1 · 없음 1" in out


def test_prior_votes_for_bundle_uses_bundle_agenda_types() -> None:
    bundle = SampleSecProvider().fetch_meeting("sample")
    types = {a.agenda_type for a in bundle.agendas}
    assert AgendaType.SAY_ON_PAY in types
    records = [
        _npx("2025-01-01", cik=bundle.cik, section="proxyTable[1]"),
        _npx("2025-01-01", cik=bundle.cik, agenda_type=AgendaType.OTHER, section="proxyTable[2]"),
    ]
    precs = prior_votes_for_bundle(records, bundle)
    want = [AgendaType.SAY_ON_PAY] + ([AgendaType.OTHER] if AgendaType.OTHER in types else [])
    assert [p.agenda_type for p in precs] == want
    # 주총일이 없으면 미래 투표가 섞일 수 있어 조회하지 않는다
    assert prior_votes_for_bundle(records, bundle.model_copy(update={"meeting_date": ""})) == []
