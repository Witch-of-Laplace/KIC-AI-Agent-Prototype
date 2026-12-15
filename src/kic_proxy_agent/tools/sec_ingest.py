"""Block 1~3: 공시 감시 · 구조화 파싱 · 핵심 표·각주 추출 인터페이스.

Top-down 설계:
- 현재(Prototype 뼈대): SampleSecProvider로 기획서 데모용 JSON(A사·B사) 로드.
- 다음 단계(Phase 1): EdgarSecProvider로 교체
  - SEC EDGAR Fair Access(User-Agent, <= 10 req/s, 원문 캐시)
  - DEF 14A / DEFA14A / 8-K 5.07 / 13F / N-PX 수집
  - Inline XBRL 파싱 + 소형 LLM 표·각주 추출
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from kic_proxy_agent.engine.precedent_lookup import prior_votes_for_bundle
from kic_proxy_agent.engine.pretier_inputs import (
    CONTEST_FORMS,
    PreTierInputsReport,
    connect_pretier_inputs,
)
from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.additional_filings import build_additional_filing_event
from kic_proxy_agent.ingest.agenda_builder import build_agendas
from kic_proxy_agent.ingest.comp_extract import CompExtraction, CompFallback, extract_sct
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, parse_def14a
from kic_proxy_agent.ingest.director_extract import (
    DirectorExtraction,
    DirectorImageFallback,
    extract_directors,
    mark_active_ceo,
)
from kic_proxy_agent.ingest.edgar_client import EdgarClient, EdgarError, sha256_hex
from kic_proxy_agent.ingest.edgar_filings import (
    CompanyFilings,
    additional_filings_after,
    download_filing,
    latest,
    list_filings,
)
from kic_proxy_agent.ingest.fact_evidence import attach_fact_evidence
from kic_proxy_agent.schemas import (
    AdditionalFilingEvent,
    FilingMetadata,
    FormType,
    HoldingRecord,
    MeetingBundle,
    MeetingVoteResult,
    NpxVoteRecord,
    normalize_cik,
)

SAMPLES_DIR = Path(__file__).resolve().parents[3] / "data" / "samples"
DEFAULT_SAMPLE_PATH = SAMPLES_DIR / "sample_meeting_acorp.json"
SAMPLE_REGISTRY = {
    "sample": SAMPLES_DIR / "sample_meeting_acorp.json",
    "acorp": SAMPLES_DIR / "sample_meeting_acorp.json",
    "bcorp": SAMPLES_DIR / "sample_meeting_bcorp.json",
}


# 표본(N-PX) 주총일과 DEF 14A 원문 주총일의 허용 차이 (연기·속개 주총 감안)
MEETING_DATE_TOLERANCE_DAYS = 45
# 위임장 접수 후 주총까지 실제로는 1~2달. 이보다 한참 늦은 날짜는 다음 해 주총 안내다
MAX_DAYS_FILING_TO_MEETING = 270


def _pick_meeting_date(candidates: list[str], filing: str) -> tuple[str | None, list[str]]:
    """접수일 ≤ 주총일 ≤ 접수일+270일 범위의 가장 이른 후보와, 범위 밖이라 버린 후보들."""
    f = date.fromisoformat(filing)
    ok = [
        c for c in candidates if 0 <= (date.fromisoformat(c) - f).days <= MAX_DAYS_FILING_TO_MEETING
    ]
    return (min(ok) if ok else None), [c for c in candidates if c not in ok]


def _pick_near(candidates: list[str], anchor: str | None) -> tuple[str | None, list[str]]:
    """접수일을 모를 때: 표본 주총일 ±45일 안에서 가장 가까운 후보와, 범위 밖이라 버린 후보들."""
    if not anchor:
        return None, list(candidates)
    a = date.fromisoformat(anchor)
    gap = {c: abs((date.fromisoformat(c) - a).days) for c in candidates}
    ok = [c for c in candidates if gap[c] <= MEETING_DATE_TOLERANCE_DAYS]
    best = min(ok, key=lambda c: (gap[c], c)) if ok else None
    return best, [c for c in candidates if c not in ok]


def _pick_fallback_date(
    mentions: dict[str, int], filing: str | None, anchor: str | None
) -> str | None:
    """보조 후보 중 범위(접수일~+270일, 접수일을 모르면 표본일 ±45일) 안에서 가장 많이 나온 날짜.

    1등이 동점이면 고르지 않는다: 주총일이 하루라도 늦으면 당해 KIC 투표가 선례로 섞인다.
    """
    if filing:
        f = date.fromisoformat(filing)
        ok = {
            d: n
            for d, n in mentions.items()
            if 0 <= (date.fromisoformat(d) - f).days <= MAX_DAYS_FILING_TO_MEETING
        }
    elif anchor:
        a = date.fromisoformat(anchor)
        ok = {
            d: n
            for d, n in mentions.items()
            if abs((date.fromisoformat(d) - a).days) <= MEETING_DATE_TOLERANCE_DAYS
        }
    else:
        return None
    ranked = sorted(ok.items(), key=lambda kv: -kv[1])
    if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
        return None
    if ranked[0][0] != min(ok):
        # 더 이른 후보가 있는데 늦은 날짜가 1등이면 기준일이 늦게 잡혀 그사이 결과가 섞일 수 있다
        return None
    return ranked[0][0]


def _as_of_fallback(filing: FilingMetadata | None, meeting_date: str | None) -> str | None:
    """주총일을 못 읽었을 때 사전 Tier 자료 기준일: 위임장 접수일, 모르면 표본(N-PX) 주총일.

    표본 주총일도 엄격히 이전(<) 자료만 쓰므로 그해 표결 결과는 빠진다 (#150 리뷰).
    """
    return filing.filing_date if filing is not None else meeting_date


_BLOCK_TAG = re.compile(r"<\s*(?:br|/p|/div|/td|/tr|/h\d|/center)[^>]*>", re.IGNORECASE)
_REGISTRANT_LABEL = re.compile(r"\(?\s*Name of Registrant as Specified", re.IGNORECASE)
_NAME_OF_TAIL = re.compile(r"\(\s*Name of\s*$", re.IGNORECASE)
_REGISTRANT_HEAD = re.compile(r"Registrant as Specified", re.IGNORECASE)
_NAME_NOISE = frozenset(
    [
        "the",
        "and",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "plc",
        "ltd",
        "limited",
        "llc",
        "lp",
        "sa",
        "nv",
        "ag",
        "holdings",
        "group",
    ]
)


def contest_registrant(body: bytes) -> str | None:
    """Schedule 14A 표지의 '(Name of Registrant as Specified in its Charter)' 바로 앞 이름."""
    text = _BLOCK_TAG.sub("\n", body.decode("utf-8", "replace"))
    lines = [
        re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", ln))).strip()
        for ln in text.split("\n")
    ]
    lines = [ln for ln in lines if ln]
    # 표지 문구가 "(Name of" / "Registrant as Specified …" 두 줄로 나뉜 원문 (CSCO·OC DFAN14A, #150)
    for i in range(len(lines) - 1, 0, -1):
        if _NAME_OF_TAIL.search(lines[i - 1]) and _REGISTRANT_HEAD.match(lines[i]):
            lines[i - 1 : i + 1] = [f"{lines[i - 1]} {lines[i]}"]
    for i, ln in enumerate(lines):
        if m := _REGISTRANT_LABEL.search(ln):
            head = ln[: m.start()].strip(" (")
            if head:
                return head
            return lines[i - 1] if i else None
    return None


def _name_tokens(name: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _NAME_NOISE}


def same_company(a: str, b: str) -> bool:
    """회사명 비교: 법인 접미사를 뺀 단어가 한쪽이 다른 쪽에 포함되면 같은 회사로 본다."""
    ta, tb = _name_tokens(a), _name_tokens(b)
    return bool(ta and tb) and (ta <= tb or tb <= ta)


def _year_before(iso_date: str) -> str:
    return (date.fromisoformat(iso_date) - timedelta(days=365)).isoformat()


class AgendasUnknownError(LookupError):
    """추가 공시가 있으나 안건이 미확정이라 재계획 대상을 정할 수 없음 (전체 재계획 필요)."""


class SecIngestionProvider(Protocol):
    """Block 1~3 수집·파싱·추출 프로바이더 인터페이스."""

    def fetch_meeting(self, meeting_ref: str) -> MeetingBundle:
        """주총 식별자(CIK/파일경로 등)로부터 파싱 완료된 MeetingBundle 반환."""
        ...

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        """DEFA14A / 8-K 추가 공시 감지 시 재계획 대상 agenda_id 목록 반환."""
        ...


class SampleSecProvider:
    """프로토타입용 샘플 주총 로더 (기획서 A사 · 후속 B사 시나리오)."""

    def __init__(self, sample_path: Path | None = None) -> None:
        self.sample_path = sample_path or DEFAULT_SAMPLE_PATH

    def fetch_meeting(self, meeting_ref: str = "sample") -> MeetingBundle:
        if meeting_ref in SAMPLE_REGISTRY:
            path = (
                self.sample_path
                if meeting_ref == "sample" and self.sample_path != DEFAULT_SAMPLE_PATH
                else SAMPLE_REGISTRY[meeting_ref]
            )
        else:
            path = Path(meeting_ref)
        with path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        return MeetingBundle.model_validate(raw)

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        # 추후 DEFA14A 감시 스케줄러 연동 시 해당 안건 ID 반환
        return []


class EdgarSecProvider:
    """SEC EDGAR 실데이터 프로바이더 (이슈 #5: Block 1 수집까지).

    최신 DEF 14A를 찾아 원문을 캐시에 받고, 파서(#12)로 섹션·표·각주(documents)와
    원문에 적힌 주총일을 채운다. 안건(agendas)은 Proposal 섹션에서 만들고(agenda_builder)
    보수(#13)·이사(#14) 추출을 붙인 뒤, 사전 Tier 입력(#16)을 연결한다:
    위임장 경쟁은 받은 submissions로, 13F 비중·전년 5.07 지지율은 주입된 데이터가 있을 때만.
    원문에 없는 값은 만들지 않으므로 못 찾은 meeting_date 등은 비워 둔다.
    """

    def __init__(
        self,
        client: EdgarClient | None = None,
        comp_fallback: CompFallback | None = None,
        *,
        director_image_fallback: DirectorImageFallback | None = None,
        holdings: list[HoldingRecord] | None = None,
        vote_results: list[MeetingVoteResult] | None = None,
        npx_records: list[NpxVoteRecord] | None = None,
    ) -> None:
        self.client = client or EdgarClient()
        self.comp_fallback = comp_fallback  # 보수 표 mini 폴백 (#13, 기본 없음)
        self.director_image_fallback = (
            director_image_fallback  # 이사 표 3단계 이미지 폴백 (기본 없음)
        )
        self.holdings = holdings  # KIC 13F 보유 (#6, 없으면 비중 유지)
        self.vote_results = vote_results  # 8-K 5.07 결과 (#6, 없으면 지지율 미기재)
        self.npx_records = npx_records  # KIC N-PX 투표 (#19, 있으면 작년 투표를 candidate 선례로)
        self.director_extractions: dict[str, DirectorExtraction] = {}
        self.agenda_warnings: dict[str, list[str]] = {}  # meeting_id -> 안건 생성 경고
        self.pretier_reports: dict[str, PreTierInputsReport] = {}
        self.comp_extractions: dict[str, CompExtraction] = {}  # meeting_id -> SCT 추출
        self._def14a_by_meeting: dict[str, FilingMetadata] = {}
        self._filings_by_meeting: dict[str, list[FilingMetadata]] = {}
        self.raw_documents: dict[str, bytes] = {}  # meeting_id -> DEF 14A 원문 (파서 입력)
        self.parsed_documents: dict[str, ParsedDef14A] = {}  # 표 행·열·XBRL 사실 (#13·#14 입력)
        # meeting_id -> MeetingBundle. 파서(#12)가 agendas를 채우면 여기 bundle도 갱신한다.
        self.bundles: dict[str, MeetingBundle] = {}
        self._public_keys: frozenset[str] | None = None  # SEC 상장사 이름 키 (겸직 문장 판단, #150)

    def _public_company_keys(self) -> frozenset[str]:
        """SEC company_tickers.json 이름 키 — 캐시에 있을 때만 읽는다 (수집 요청을 늘리지 않음).

        캐시는 티커 조회(resolve_cik)나 `ingest batch` 온라인 실행이 채운다. 없으면 빈 집합 = 문장 읽기 생략.
        """
        if self._public_keys is None:
            from kic_proxy_agent.ingest.security_map import (
                COMPANY_TICKERS_URL,
                load_public_company_keys,
            )

            self._public_keys = frozenset()
            if self.client.cache_path(COMPANY_TICKERS_URL).exists():
                try:
                    self._public_keys = load_public_company_keys(self.client)
                except (EdgarError, OSError, ValueError, KeyError):
                    pass
        return self._public_keys

    def fetch_meeting(
        self,
        meeting_ref: str,
        *,
        year: int | None = None,
        meeting_date: str | None = None,
        accession: str | None = None,
    ) -> MeetingBundle:
        """meeting_ref = CIK. 가장 최근 DEF 14A 기준.

        - `meeting_date`(YYYY-MM-DD, 예: N-PX 주총일)가 있으면 그 주총일 이전 1년 안에 접수된
          DEF 14A 중 가장 최근 것 (N-PX 연도는 7월~6월이라 접수 연도와 다를 수 있다).
        - 아니면 `year`가 있으면 그해 접수분 중 최근, 둘 다 없으면 최신.
        - `accession`(접수번호, 대기열 #207)이 있으면 그 공시만 쓴다.
        """
        company = list_filings(self.client, meeting_ref)
        if accession:
            candidates = [f for f in company.filings if f.accession_number == accession]
            when = f" (접수번호 {accession})"
        elif meeting_date:
            since = _year_before(meeting_date)
            candidates = [f for f in company.filings if since <= f.filing_date <= meeting_date]
            when = f" (주총일 {meeting_date} 이전 1년 접수)"
        else:
            candidates = [
                f for f in company.filings if year is None or f.filing_date.startswith(f"{year}-")
            ]
            when = f" ({year}년 접수)" if year is not None else ""
        def14a = latest(candidates, FormType.DEF_14A)
        if def14a is None:
            raise LookupError(f"CIK {company.cik}의 DEF 14A{when}가 없습니다")
        def14a, body = download_filing(self.client, def14a)
        meeting_id = f"MTG-{company.cik}-{def14a.accession_number}"
        self._def14a_by_meeting[meeting_id] = def14a
        self._filings_by_meeting[meeting_id] = company.filings
        return self._build_bundle(
            company, meeting_id, body, filing=def14a, meeting_date=meeting_date
        )

    def _own_contest_submissions(
        self, company: CompanyFilings, meeting_id: str
    ) -> dict[str, Any] | None:
        """위임장 경쟁 서식 중 표지 Registrant가 다른 회사인 공시(이 회사가 남의 주총에 낸
        DFAN14A 등, 예: LLY → Centessa 인수)를 뺀 submissions. 원문을 못 읽으면 남긴다."""
        subs = company.submissions
        cols = (subs or {}).get("filings", {}).get("recent", {})
        forms = cols.get("form", [])
        if not any(f in CONTEST_FORMS for f in forms):
            return subs or None
        keep = []
        for i, form in enumerate(forms):
            if form in CONTEST_FORMS:
                acc = cols["accessionNumber"][i]
                url = (
                    f"https://www.sec.gov/Archives/edgar/data/{int(company.cik)}/"
                    f"{acc.replace('-', '')}/{cols['primaryDocument'][i]}"
                )
                try:
                    reg = contest_registrant(self.client.get(url))
                except (EdgarError, OSError, KeyError, IndexError):
                    reg = None  # 확인 못 하면 위험 쪽(경쟁 유지)
                if reg and not same_company(reg, company.name):
                    self.agenda_warnings.setdefault(meeting_id, []).append(
                        f"{form} {acc}: 표지 Registrant '{reg}' ≠ {company.name} — 위임장 경쟁에서 제외"
                    )
                    continue
            keep.append(i)
        recent = {k: [v[i] for i in keep] if isinstance(v, list) else v for k, v in cols.items()}
        return {**subs, "filings": {**subs["filings"], "recent": recent}}

    def fetch_cached_def14a(
        self,
        cik: str,
        *,
        source_url: str,
        company_name: str,
        ticker: str = "",
        meeting_date: str | None = None,
    ) -> MeetingBundle:
        """공시 목록(submissions) 없이 캐시의 DEF 14A 원문 하나로 bundle을 만든다 (#30 오프라인).

        회사명·티커·원문 주소는 앞서 SEC에서 받은 값(일괄 수집 결과)을 넘긴다. 접수일을 모르므로
        주총일은 표본(N-PX) 주총일 ±45일 안의 원문 후보만 쓰고, 추가 공시·위임장 경쟁은 확인하지
        않는다(경고로 남김). 원문은 client 캐시에서 읽는다 (오프라인 client면 네트워크 없음).
        """
        acc = source_url.rstrip("/").split("/")[-2] if source_url.count("/") >= 2 else ""
        if not (acc.isdigit() and len(acc) == 18):
            raise LookupError(f"DEF 14A 주소에서 accession을 읽지 못함: {source_url}")
        body = self.client.get(source_url)
        company = CompanyFilings(
            cik=normalize_cik(cik), name=company_name, tickers=[ticker] if ticker else []
        )
        meeting_id = f"MTG-{company.cik}-{acc[:10]}-{acc[10:12]}-{acc[12:]}"
        bundle = self._build_bundle(
            company, meeting_id, body, filing=None, meeting_date=meeting_date, url=source_url
        )
        self.agenda_warnings[meeting_id].append(
            "공시 목록(submissions) 캐시 없음 — 접수일·추가 공시(DEFA14A·8-K)·위임장 경쟁 확인 생략"
        )
        return bundle

    def _build_bundle(
        self,
        company: CompanyFilings,
        meeting_id: str,
        body: bytes,
        *,
        filing: FilingMetadata | None,
        meeting_date: str | None,
        url: str = "",
    ) -> MeetingBundle:
        self.raw_documents[meeting_id] = body
        parsed = self.parsed_documents[meeting_id] = parse_def14a(body)
        if filing is not None:
            # 다음 해 주총 안내(주주제안 마감 등)·접수일 이전 날짜는 주총일로 쓰지 않는다
            parsed.meeting_date, dropped = _pick_meeting_date(
                parsed.meeting_date_candidates, filing.filing_date
            )
        else:
            parsed.meeting_date, dropped = _pick_near(parsed.meeting_date_candidates, meeting_date)
        if not parsed.meeting_date:
            parsed.meeting_date = _pick_fallback_date(
                parsed.meeting_date_mentions,
                filing.filing_date if filing is not None else None,
                meeting_date,
            )
        if meeting_date and parsed.meeting_date:
            gap = abs(
                (date.fromisoformat(parsed.meeting_date) - date.fromisoformat(meeting_date)).days
            )
            if gap > MEETING_DATE_TOLERANCE_DAYS:
                # 임시주총(DEFM14A 등)이거나 다음 정기주총 위임장이 먼저 나온 경우: 다른 주총을 평가하지 않는다
                raise LookupError(
                    f"CIK {company.cik}: DEF 14A 주총일 {parsed.meeting_date}이 "
                    f"표본 주총일 {meeting_date}과 {gap}일 차이 — 다른 주총의 위임장"
                )
        comp = self.comp_extractions[meeting_id] = extract_sct(parsed, self.comp_fallback)
        dirs = self.director_extractions[meeting_id] = extract_directors(
            parsed,
            self._public_company_keys(),
            company.name or "",
            image_fallback=self.director_image_fallback,
        )
        mark_active_ceo(dirs, comp)
        built = build_agendas(parsed, directors=dirs, comp=comp)
        self.agenda_warnings[meeting_id] = built.warnings
        if dropped and filing is not None:
            self.agenda_warnings[meeting_id].append(
                f"주총일 후보 {dropped}는 접수일 {filing.filing_date} 이전이거나 "
                f"{MAX_DAYS_FILING_TO_MEETING}일 넘게 뒤 — 이번 주총일로 쓰지 않음"
            )
        elif dropped:
            self.agenda_warnings[meeting_id].append(
                f"주총일 후보 {dropped}는 표본 주총일 {meeting_date}과 "
                f"{MEETING_DATE_TOLERANCE_DAYS}일 넘게 차이 — 이번 주총일로 쓰지 않음"
            )
        if meeting_date and not parsed.meeting_date:
            # 원문에서 주총일을 못 찾으면 표본(N-PX) 날짜로 채우지 않고 경고만 남긴다
            self.agenda_warnings[meeting_id].append(
                f"원문에서 주총일을 못 찾음 — 표본 주총일 {meeting_date}과 대조하지 못함"
            )
        bundle = MeetingBundle(
            meeting_id=meeting_id,
            cik=company.cik,
            company_name=company.name,
            ticker=company.tickers[0] if company.tickers else "",
            meeting_date=parsed.meeting_date or "",
            filing_type=(filing.form_type if filing else FormType.DEF_14A).value,
            filing_url=filing.source_url if filing else url,
            filing_hash=sha256_hex(body),
            collected_at=datetime.now(UTC).isoformat(),
            xbrl_reconciliation=reconcile_xbrl(parsed, comp),
            documents=parsed.to_chunks(),
            agendas=built.agendas,
        )
        bundle, report = connect_pretier_inputs(
            bundle,
            holdings=self.holdings,
            vote_results=self.vote_results,
            submissions=self._own_contest_submissions(company, meeting_id),
            # 주총일을 못 찾으면 DEF 14A 접수일 기준 1년 안의 경쟁 서식만 본다
            contest_since=(
                None if bundle.meeting_date or filing is None else _year_before(filing.filing_date)
            ),
            as_of_fallback=_as_of_fallback(filing, meeting_date),
        )
        # TSR(XBRL)·전년 지지율(8-K 5.07)을 인용 가능한 근거 조각으로 (#150)
        bundle = attach_fact_evidence(bundle, self.vote_results)
        if self.npx_records is not None:
            bundle.prior_kic_votes = prior_votes_for_bundle(self.npx_records, bundle)
        self.pretier_reports[meeting_id] = report
        self.bundles[meeting_id] = bundle
        return bundle

    def _download_additional(self, meeting_id: str) -> list[tuple[FilingMetadata, bytes]]:
        def14a = self._def14a_by_meeting.get(meeting_id)
        if def14a is None:
            return []
        # fetch_meeting에서 받은 목록을 재사용 (같은 실행 안에서 목록을 다시 받지 않음)
        filings = self._filings_by_meeting.get(meeting_id, [])
        return [download_filing(self.client, f) for f in additional_filings_after(filings, def14a)]

    def find_additional_filings(self, meeting_id: str) -> list[FilingMetadata]:
        """DEF 14A 이후 나온 DEFA14A·8-K 목록 (원문도 캐시에 받아 둠)."""
        return [meta for meta, _ in self._download_additional(meeting_id)]

    def build_events(
        self, meeting_id: str, meeting: MeetingBundle | None = None
    ) -> list[AdditionalFilingEvent]:
        """추가 공시마다 재계획 이벤트를 만든다 (위임장과 무관한 8-K만 빠짐).

        `meeting`: 안건이 채워진 MeetingBundle(그래프가 가진 것). 없으면 fetch_meeting의 bundle.
        안건을 모르면(파서 #12 전) 이벤트는 affected_agenda_ids=[]·"안건 미확정" 사유로 남는다.
        """
        bundle = meeting or self.bundles.get(meeting_id)
        if bundle is None:
            return []
        events = (
            build_additional_filing_event(meta, body, bundle)
            for meta, body in self._download_additional(meeting_id)
        )
        return [e for e in events if e is not None]

    def check_additional_filings(
        self, meeting_id: str, meeting: MeetingBundle | None = None
    ) -> list[str]:
        """추가 공시로 재계획할 agenda_id (여러 공시의 합집합, 안건 순서 유지).

        안건을 몰라 대상을 정할 수 없는 공시가 있으면 조용히 버리지 않고 AgendasUnknownError.
        """
        events = self.build_events(meeting_id, meeting)
        unknown = [e.summary for e in events if not e.affected_agenda_ids]
        if unknown:
            raise AgendasUnknownError("; ".join(unknown))
        affected = {aid for e in events for aid in e.affected_agenda_ids}
        bundle = meeting or self.bundles.get(meeting_id)
        return [a.agenda_id for a in bundle.agendas if a.agenda_id in affected] if bundle else []
