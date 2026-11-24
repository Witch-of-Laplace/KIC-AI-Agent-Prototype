"""8-K Item 5.07 주총 결과 표 → MeetingVoteResult (전년 Say-on-Pay 지지율 · 이슈 #6).

표 머리행이 투표 항목(For·Against·Abstain·Broker Non-Votes)만으로 된 단일 결과 표만 읽는다.
이사 후보별 표(첫 열이 이름)와 빈도 투표 표(1 Year…)는 건너뛴다. 안건 종류는 표 바로 앞 글로 판단.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser

from kic_proxy_agent.ingest.edgar_client import EdgarClient
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_URL, download_filing, parse_submissions
from kic_proxy_agent.schemas import AgendaType, FormType, MeetingVoteResult, normalize_cik

_LABELS = {
    "for": "votes_for",
    "votes for": "votes_for",
    "against": "votes_against",
    "votes against": "votes_against",
    "withheld": "votes_against",
    "votes withheld": "votes_against",
    "abstain": "abstentions",
    "abstained": "abstentions",
    "abstentions": "abstentions",
    "abstention": "abstentions",
    "votes abstained": "abstentions",
    "broker non-votes": "broker_non_votes",
    "broker non-vote": "broker_non_votes",
    "broker non votes": "broker_non_votes",
}
_DASHES = {"-", "—", "–"}  # 원문 표의 대시 = 0표
_DATE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}"
)
# 위에서부터 차례로 검사: 주주제안은 보수 관련이어도 say-on-pay가 아니므로 먼저 본다
_KINDS = [
    (re.compile(r"frequency", re.IGNORECASE), None),
    (re.compile(r"(share|stock)holder proposal", re.IGNORECASE), AgendaType.SHAREHOLDER_PROPOSAL),
    (
        re.compile(
            r"executive compensation|executive officer compensation|say[- ]on[- ]pay", re.IGNORECASE
        ),
        AgendaType.SAY_ON_PAY,
    ),
    (
        re.compile(r"ratif\w*.*(auditor|accounting firm)", re.IGNORECASE),
        AgendaType.AUDITOR_RATIFICATION,
    ),
    (re.compile(r"election of directors", re.IGNORECASE), AgendaType.DIRECTOR_ELECTION),
]


class _Blocks(HTMLParser):
    """본문을 순서대로 ('text', str) / ('table', [[셀]]) 블록으로 나눈다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, object]] = []
        self._text: list[str] = []
        self._rows: list[list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag == "table":
            self._flush()
            self._rows = []
        elif tag == "tr" and self._rows is not None:
            self._rows.append([])
        elif tag in ("td", "th") and self._rows:
            self._rows[-1].append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "table" and self._rows is not None:
            self.blocks.append(("table", self._rows))
            self._rows = None

    def handle_data(self, data: str) -> None:
        if self._rows and self._rows[-1]:
            self._rows[-1][-1] += data
        elif self._rows is None:
            self._text.append(data)

    def _flush(self) -> None:
        self.blocks.append(("text", " ".join("".join(self._text).split())))
        self._text = []

    def close(self) -> None:
        super().close()
        self._flush()


def _cells(row: list[str]) -> list[str]:
    return [c for c in (" ".join(x.split()) for x in row) if c]


def _number(cell: str) -> int | None:
    cell = cell.replace(",", "").replace("$", "").strip()
    if cell in _DASHES:
        return 0
    return int(cell) if cell.isdigit() else None


def _kind(text: str) -> AgendaType | None:
    for pattern, kind in _KINDS:
        if pattern.search(text):
            return kind
    return AgendaType.OTHER


@dataclass
class VoteResults:
    results: list[MeetingVoteResult] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "accession 위치: 사유"


def parse_item_507(
    html: str, *, cik: str, accession_number: str, skipped: list[str] | None = None
) -> list[MeetingVoteResult]:
    """Item 5.07 결과 표를 안건별 MeetingVoteResult로. 주총일을 원문에서 못 찾으면 ValueError.

    `skipped`를 주면 읽지 않은 표의 "accession 위치: 사유"를 덧붙인다.
    """
    skipped = [] if skipped is None else skipped
    parser = _Blocks()
    parser.feed(html)
    parser.close()
    full_text = " ".join(str(b) for k, b in parser.blocks if k == "text")
    start = full_text.find("5.07")
    found = _DATE.search(full_text, max(start, 0))
    if found is None:
        raise ValueError("Item 5.07 원문에서 주총일을 찾지 못했습니다")
    meeting_date = datetime.strptime(found.group(0), "%B %d, %Y").strftime("%Y-%m-%d")

    results: list[MeetingVoteResult] = []
    before = ""
    table_no = 0
    for kind_name, block in parser.blocks:
        if kind_name == "text":
            before = str(block)
            continue
        rows = [_cells(r) for r in block if _cells(r)]  # type: ignore[union-attr]
        loc = f"Item 5.07 table[{table_no}]"
        table_no += 1
        agenda = _kind(before)
        where = f"{accession_number} {loc}"
        if agenda is None:
            skipped.append(f"{where}: 빈도 투표 표")
            continue
        if len(rows) != 2:
            skipped.append(f"{where}: 행 {len(rows)}개 (머리행+값 1행 아님)")
            continue
        header = [h.lower() for h in rows[0]]
        values = [_number(v) for v in rows[1]]
        unknown = [h for h in header if h not in _LABELS]
        if len(header) != len(values) or unknown or None in values:
            skipped.append(f"{where}: 머리행 {rows[0]} 해석 불가")
            continue
        counts = {_LABELS[h]: v for h, v in zip(header, values, strict=True)}
        if "votes_for" not in counts or "votes_against" not in counts:
            skipped.append(f"{where}: For/Against 열 없음")
            continue
        results.append(
            MeetingVoteResult(
                cik=cik,
                meeting_date=meeting_date,
                agenda_type=agenda,
                proposal_desc=before[:300],
                source_accession_number=accession_number,
                source_section=loc,
                **counts,
            )
        )
    return results


def say_on_pay_result(results: list[MeetingVoteResult]) -> MeetingVoteResult | None:
    return next((r for r in results if r.agenda_type is AgendaType.SAY_ON_PAY), None)


def load_vote_results(client: EdgarClient, cik: str, since: str = "2024-01-01") -> VoteResults:
    """회사의 Item 5.07 8-K(submissions `items` 열로 선별)를 받아 결과 표를 파싱한다.

    공시 하나의 형식이 달라 파싱에 실패해도 나머지는 계속 읽고, 실패는 skipped에 남긴다.
    """
    body = client.get(SUBMISSIONS_URL.format(cik=normalize_cik(cik)), use_cache=False)
    raw = json.loads(body)
    recent = raw.get("filings", {}).get("recent", {})
    items = dict(zip(recent.get("accessionNumber", []), recent.get("items", []), strict=False))
    out = VoteResults()
    for f in parse_submissions(raw, forms=(FormType.FORM_8K,), since=since).filings:
        if "5.07" not in str(items.get(f.accession_number, "")):
            continue
        _, doc = download_filing(client, f)
        html = doc.decode("utf-8", errors="replace")
        try:
            out.results += parse_item_507(
                html, cik=f.cik, accession_number=f.accession_number, skipped=out.skipped
            )
        except ValueError as e:
            out.skipped.append(f"{f.accession_number}: {e}")
    return out
