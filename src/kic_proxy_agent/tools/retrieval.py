"""Block 7 Investigator & Block 9 Auditor용 읽기 전용 하이브리드 검색 도구 (이슈 #18).

기획서 p.6 보안·검색 원칙:
- 모든 도구는 읽기 전용(Read-Only)이며 외부 상태 변경이나 투표 제출 권한이 없다.
- 위임장 원문은 'BM25 어휘 검색 + 문자 n-gram(또는 외부 pgvector dense_scorer) RRF 융합
  + 핵심 표·각주 및 각주 번호 앵커 우선'으로 반환하고 반드시 doc_id를 붙인다.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import AgendaType, DocumentChunk, EvidenceItem, MeetingBundle

DenseScorer = Callable[[str, DocumentChunk], float]

_TOKEN_RE = re.compile(r"[a-z0-9가-힣]+")
_QUERY_FN_NUM_RE = re.compile(
    r"\b(?:footnotes?|notes?|fn)\s*(?:no\.?\s*|#\s*)?\(?(\d+)\)?(?!\w)", re.IGNORECASE
)
_QUERY_FN_ALPHA_RE = re.compile(
    r"\b(?:footnotes?\s*(?:no\.?\s*|#\s*)?\(?([a-z])\)?(?!\w)|(?:notes?|fn)\s*\(([a-z])\))",
    re.IGNORECASE,
)
_FN_ID_TAIL_RE = re.compile(r"\bfn-(?:[a-z0-9]+-)*\(?([0-9]+|[a-z*])\)?(?!\w)", re.IGNORECASE)
_DOC_PROP_NUM_RE = re.compile(r"(?:^|-)PROP-(\d+)(?=-|$)", re.IGNORECASE)
_QUERY_PROP_NUM_RE = re.compile(
    r"\b(?:proposals?|prop|items?)\s*(?:no\.?\s*|#\s*)?(\d+)\b", re.IGNORECASE
)
_CHROME_PAGE_RE = re.compile(
    r"\b(?:\d{1,3}|[ivxlcdm]{1,5}|[a-z]-\d{1,3})\b|[\u200b|•·\-—–]+",
    re.IGNORECASE,
)
_LONG_NAV_EXCLUDE_RE = re.compile(
    r"\b(?:recommends?\s+a\s+vote|vote\s+required|quorum)\b",
    re.IGNORECASE,
)
_LONG_NAV_MIN_REPEATS = 15
_TINY_TABLE_BODY_TOKENS = 30
_SUBSTANTIVE_TABLE_MIN_CHARS = 160


def _chrome_signature(doc: DocumentChunk) -> str | None:
    """빈 청크, 짧은 1줄 페이지 머리·꼬리표(table), 또는 'Table of Contents' 링크·목차 표 키 반환."""
    txt = doc.text.strip()
    if not txt:
        return ""
    if doc.kind == "table" and (
        doc.section.strip().lower() == "table of contents"
        or "table-of-contents" in doc.doc_id.lower()
    ):
        return "table of contents"
    if len(txt) > 80 or "\n" in txt or any(c in txt for c in "☐☑☒"):
        return None
    sig = " ".join(_CHROME_PAGE_RE.sub(" ", txt).lower().split())
    if doc.kind == "table" or (doc.kind == "section" and sig == "table of contents"):
        return sig
    return None


def _long_chrome_signature(doc: DocumentChunk) -> str | None:
    """81~350자 1줄 표 중 쪽마다 반복되는 상단 내비게이션 바 후보 키 반환(권고·정족수 안내는 제외)."""
    if doc.kind != "table":
        return None
    txt = doc.text.strip()
    if not (80 < len(txt) <= 350) or "\n" in txt or any(c in txt for c in "☐☑☒"):
        return None
    if _LONG_NAV_EXCLUDE_RE.search(txt):
        return None
    sig = " ".join(_CHROME_PAGE_RE.sub(" ", txt).lower().split())
    return sig or None


def _is_substantive_table(doc: DocumentChunk) -> bool:
    """각주·표 우선 가산 대상인 실질 표 판정(짧은 URL·1줄 배너 표의 서술 섹션 역전 방지)."""
    txt = doc.text.strip()
    return len(txt) >= _SUBSTANTIVE_TABLE_MIN_CHARS or (
        "\n" in txt and any(ch in txt for ch in "$%")
    )


_STOPWORDS = frozenset(
    {"the", "of", "and", "to", "in", "for", "a", "an", "is", "are", "was", "were"}
    | {"with", "by", "on", "at", "from", "as", "that", "this", "be", "or"}
)
_DOMAIN_SYNONYM_RULES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"\bshareholders?\b", re.IGNORECASE), ("stockholder", "stockholders")),
    (re.compile(r"\bstockholders?\b", re.IGNORECASE), ("shareholder", "shareholders")),
    (re.compile(r"\bclawbacks?\b", re.IGNORECASE), ("recoupment", "recovery")),
    (re.compile(r"\brecoupment\b", re.IGNORECASE), ("clawback", "recovery")),
    (re.compile(r"\bgross[- ]?ups?\b|\bexcise\b", re.IGNORECASE), ("280g", "excise", "gross")),
    (re.compile(r"\b280g\b", re.IGNORECASE), ("gross", "excise", "parachute")),
    (
        re.compile(r"\bgolden\s+parachutes?\b", re.IGNORECASE),
        ("severance", "change", "control", "280g"),
    ),
    (
        re.compile(
            r"\b(?:one[- ]?time|sign[- ]?on|retention\s+(?:award|grant|bonus)|"
            r"special\s+(?:award|grant|bonus|retention))\b",
            re.IGNORECASE,
        ),
        ("retention", "special", "inducement", "discretionary", "one", "time"),
    ),
    (
        re.compile(r"\bsay[- ]?on[- ]?pay\b", re.IGNORECASE),
        ("advisory", "executive", "compensation"),
    ),
    (
        re.compile(r"\boverboard(?:ed|ing)?\b", re.IGNORECASE),
        ("outside", "boards", "directorships"),
    ),
    (re.compile(r"\bnon[- ]?audit\b", re.IGNORECASE), ("tax", "related", "fees")),
)
_SYNONYM_BM25_WEIGHT = 0.35


def _expand_domain_synonyms(query: str, existing: set[str]) -> list[str]:
    """보수·지배구조 도메인 동의어를 경량 확장한다(원본 질의에 없는 토큰만 반환)."""
    added: list[str] = []
    seen = set(existing)
    for pattern, extras in _DOMAIN_SYNONYM_RULES:
        if pattern.search(query):
            for tok in extras:
                if tok not in seen:
                    seen.add(tok)
                    added.append(tok)
    return added


def _tokenize(text: str) -> list[str]:
    """영문·숫자·한글 토큰화 (하이픈 분리, 불용어 제거, 각주 번호용 숫자 보존)."""
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(text.lower()):
        if tok in _STOPWORDS:
            continue
        if len(tok) >= 2 or tok.isdigit():
            tokens.append(tok)
    return tokens


def _char_ngrams(text: str, n: int = 3) -> Counter[str]:
    """하이픈·공백·어미 변형에 강건한 문자 n-gram 빈도 벡터."""
    compact = "".join(_TOKEN_RE.findall(text.lower()))
    if len(compact) < n:
        return Counter([compact]) if compact else Counter()
    return Counter(compact[i : i + n] for i in range(len(compact) - n + 1))


def _norm_fn_marker(raw: str) -> set[str]:
    m = raw.strip("()[] ").lower()
    if not m:
        return set()
    return {m, m.lstrip("0") or "0"} if m.isdigit() else {m}


def _extract_footnote_numbers(text: str) -> set[str]:
    out: set[str] = set()
    for num in _QUERY_FN_NUM_RE.findall(text):
        out |= _norm_fn_marker(num)
    for g1, g2 in _QUERY_FN_ALPHA_RE.findall(text):
        out |= _norm_fn_marker(g1 or g2)
    for tail in _FN_ID_TAIL_RE.findall(text):
        out |= _norm_fn_marker(tail)
    return out


def _extract_doc_footnote_markers(doc: DocumentChunk) -> set[str]:
    out = _extract_footnote_numbers(doc.section)
    if doc.doc_id.upper().startswith("FN-"):
        tail = doc.doc_id.rsplit("-", 1)[-1].strip("()[] ")
        if tail.isdigit() or len(tail) == 1:
            out |= _norm_fn_marker(tail)
    return out


def _cosine_similarity(a: Counter[str], norm_a: float, b: Counter[str], norm_b: float) -> float:
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(val * b[k] for k, val in a.items() if k in b)
    return dot / (norm_a * norm_b)


def extract_proposal_anchor(doc_ids: Sequence[str]) -> str | None:
    """안건 기본 연결 `source_doc_ids`에서 `PROP-{n}` 가족 앵커를 추출한다."""
    for did in doc_ids:
        if m := _DOC_PROP_NUM_RE.search(did):
            return f"PROP-{m.group(1)}"
    return None


@dataclass(frozen=True)
class RetrievalEvalReport:
    """각주 질의 세트 Recall@K 평가 결과 (이슈 #18 완료 기준 보고용)."""

    k: int
    total_queries: int
    hits: int
    recall_at_k_pct: float
    missed_queries: list[str] = field(default_factory=list)


class ReadOnlyToolkit:
    """안건 탐색과 검증을 위한 읽기 전용 하이브리드 검색 도구 집합."""

    def __init__(
        self,
        meeting: MeetingBundle,
        rule_engine: RuleEngine,
        *,
        dense_scorer: DenseScorer | None = None,
    ) -> None:
        self.meeting = meeting
        self.rule_engine = rule_engine
        self.dense_scorer = dense_scorer
        self._docs: list[DocumentChunk] = list(meeting.documents)
        self._docs_by_id: dict[str, DocumentChunk] = {d.doc_id: d for d in self._docs}

        # BM25 및 문자 3-gram 인덱스 사전 구축 (섹션·각주 제목 가중치 2x, 하위 표 상속 제목 1x)
        self._tf: list[Counter[str]] = []
        self._doc_len: list[int] = []
        self._body_len: list[int] = []
        self._substantive_table: list[bool] = []
        self._df: Counter[str] = Counter()
        self._ngrams: list[tuple[Counter[str], float]] = []
        self._fn_anchors: list[set[str]] = []
        self._doc_prop_nums: list[str | None] = []

        for doc in self._docs:
            sec_tokens = _tokenize(f"{doc.doc_id} {doc.section}")
            body_tokens = _tokenize(doc.text)
            tf = Counter(body_tokens)
            sec_weight = 1 if doc.kind == "table" else 2
            for tok in sec_tokens:
                tf[tok] += sec_weight
            self._tf.append(tf)
            self._doc_len.append(sum(tf.values()))
            self._body_len.append(len(body_tokens))
            self._substantive_table.append(doc.kind == "table" and _is_substantive_table(doc))
            for tok in tf:
                self._df[tok] += 1

            ng = _char_ngrams(f"{doc.section} {doc.text}")
            norm = math.sqrt(sum(v * v for v in ng.values()))
            self._ngrams.append((ng, norm))
            self._fn_anchors.append(_extract_doc_footnote_markers(doc))
            self._doc_prop_nums.append(
                m.group(1) if (m := _DOC_PROP_NUM_RE.search(doc.doc_id)) else None
            )

        chrome_sigs = [_chrome_signature(doc) for doc in self._docs]
        sig_counts = Counter(sig for sig in chrome_sigs if sig)
        long_sigs = [_long_chrome_signature(doc) for doc in self._docs]
        long_counts = Counter(sig for sig in long_sigs if sig)
        self._is_chrome_chunk: list[bool] = [
            (
                sig is not None
                and (
                    sig in ("", "table of contents")
                    or "proxy statement" in sig
                    or sig_counts[sig] >= 3
                )
            )
            or (lsig is not None and long_counts[lsig] >= _LONG_NAV_MIN_REPEATS)
            for sig, lsig in zip(chrome_sigs, long_sigs, strict=True)
        ]
        self._avgdl = (sum(self._doc_len) / len(self._doc_len)) if self._doc_len else 1.0

    def get_valid_doc_ids(self) -> set[str]:
        return set(self._docs_by_id.keys())

    def get_documents_by_ids(self, doc_ids: list[str]) -> list[EvidenceItem]:
        """지정된 원문 ID 목록을 EvidenceItem으로 반환."""
        items: list[EvidenceItem] = []
        for doc_id in doc_ids:
            doc = self._docs_by_id.get(doc_id)
            if doc:
                items.append(self._to_evidence(doc))
        return items

    def _bm25_scores(
        self, query_tokens: list[str], *, k1: float = 1.5, b: float = 0.75
    ) -> list[float]:
        n_docs = len(self._docs)
        if not query_tokens or n_docs == 0:
            return [0.0] * n_docs
        unique_q = set(query_tokens)
        scores = [0.0] * n_docs
        for idx, tf in enumerate(self._tf):
            dl: float = float(self._doc_len[idx] or 1)
            if self._docs[idx].kind == "table" and self._body_len[idx] < _TINY_TABLE_BODY_TOKENS:
                dl = max(dl, self._avgdl)
            denom_norm = k1 * (1.0 - b + b * (dl / self._avgdl))
            total = 0.0
            for tok in unique_q:
                freq = tf.get(tok, 0)
                if freq == 0:
                    continue
                df = self._df[tok]
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                total += idf * ((freq * (k1 + 1.0)) / (freq + denom_norm))
            scores[idx] = total
        return scores

    def search_sections_and_footnotes(
        self,
        query: str,
        *,
        prefer_footnotes: bool = True,
        top_k: int = 3,
        anchor_proposal_prefix: str | None = None,
    ) -> list[EvidenceItem]:
        """BM25 + 문자 n-gram/외부 dense RRF 하이브리드 검색 (핵심 표·각주 및 선택적 Proposal 범위 우선)."""
        if not self._docs or not query.strip() or top_k <= 0:
            return []

        anchor_num: str | None = None
        if anchor_proposal_prefix:
            if m := _DOC_PROP_NUM_RE.search(anchor_proposal_prefix):
                anchor_num = m.group(1)
            elif anchor_proposal_prefix.strip().isdigit():
                anchor_num = anchor_proposal_prefix.strip()
        explicit_q_props = set(_QUERY_PROP_NUM_RE.findall(query)) if anchor_num else set()

        q_tokens = _tokenize(query)
        q_ng = _char_ngrams(query)
        q_norm = math.sqrt(sum(v * v for v in q_ng.values()))
        q_fn_nums = _extract_footnote_numbers(query)

        bm25 = self._bm25_scores(q_tokens)
        syn_tokens = _expand_domain_synonyms(query, set(q_tokens))
        if syn_tokens:
            syn_bm25 = self._bm25_scores(syn_tokens)
            bm25 = [
                base + _SYNONYM_BM25_WEIGHT * syn for base, syn in zip(bm25, syn_bm25, strict=True)
            ]
        ng_scores = [_cosine_similarity(q_ng, q_norm, ng, norm) for ng, norm in self._ngrams]
        dense_scores = (
            [float(self.dense_scorer(query, doc)) for doc in self._docs]
            if self.dense_scorer is not None
            else None
        )

        # 하이브리드 점수 융합: 정규화 BM25(매칭 강도 보존) + RRF(랭크 안정성) + n-gram/dense
        rrf_k = 10.0
        rrf: dict[int, float] = {}
        candidates: set[int] = set()

        def _add_rank_list(indices_scores: list[tuple[int, float]], weight: float) -> None:
            indices_scores.sort(key=lambda pair: pair[1], reverse=True)
            rank = 0
            for idx, _ in indices_scores:
                if self._is_chrome_chunk[idx]:
                    continue
                rank += 1
                candidates.add(idx)
                rrf[idx] = rrf.get(idx, 0.0) + weight / (rrf_k + rank)

        bm25_hits = [(i, s) for i, s in enumerate(bm25) if s > 0.0]
        if bm25_hits:
            _add_rank_list(bm25_hits, weight=1.2)

        ng_hits = [(i, s) for i, s in enumerate(ng_scores) if s >= 0.14]
        if ng_hits:
            _add_rank_list(ng_hits, weight=0.8)

        if dense_scores is not None:
            dense_hits = [(i, s) for i, s in enumerate(dense_scores) if s >= 0.20]
            if dense_hits:
                _add_rank_list(dense_hits, weight=1.4)

        if q_fn_nums:
            for i, anchors in enumerate(self._fn_anchors):
                if (
                    self._docs[i].kind == "footnote"
                    and (q_fn_nums & anchors)
                    and not self._is_chrome_chunk[i]
                ):
                    candidates.add(i)

        if not candidates:
            return []

        max_bm25 = max((bm25[i] for i in candidates), default=0.0)
        max_rrf = max(rrf.values(), default=1.0)
        max_dense = (
            max((dense_scores[i] for i in candidates if dense_scores[i] >= 0.20), default=0.0)
            if dense_scores is not None
            else 0.0
        )

        fused: dict[int, float] = {}
        for idx in candidates:
            bm25_norm = (bm25[idx] / max_bm25) if max_bm25 > 0.0 else 0.0
            rrf_norm = rrf.get(idx, 0.0) / max_rrf
            ng_val = ng_scores[idx] if ng_scores[idx] >= 0.14 else 0.0
            if dense_scores is not None and max_dense > 0.0:
                dense_norm = (dense_scores[idx] / max_dense) if dense_scores[idx] >= 0.20 else 0.0
                score = 0.45 * bm25_norm + 0.35 * dense_norm + 0.10 * ng_val + 0.10 * rrf_norm
            else:
                score = 0.60 * bm25_norm + 0.20 * ng_val + 0.20 * rrf_norm

            # 표·각주 우선 가산(동급 매칭 타이브레이크) 및 명시적 각주 번호 앵커("Footnote 4") 강가산
            doc = self._docs[idx]
            doc_prop = self._doc_prop_nums[idx]
            if prefer_footnotes and (doc.kind == "footnote" or self._substantive_table[idx]):
                score += 0.08
            if (
                q_fn_nums
                and doc.kind == "footnote"
                and (q_fn_nums & self._fn_anchors[idx])
                and (
                    anchor_num is None
                    or doc_prop in (None, anchor_num)
                    or doc_prop in explicit_q_props
                )
            ):
                score += 0.35
            if anchor_num is not None and not (explicit_q_props - {anchor_num}):
                if doc_prop == anchor_num:
                    score += 0.25
                elif doc_prop is not None:
                    score = max(0.0, score - 0.30)
            fused[idx] = score

        ranked = sorted(
            fused.items(),
            key=lambda pair: (pair[1], bm25[pair[0]], ng_scores[pair[0]]),
            reverse=True,
        )
        return [self._to_evidence(self._docs[idx]) for idx, _ in ranked[:top_k]]

    @staticmethod
    def _to_evidence(doc: DocumentChunk) -> EvidenceItem:
        return EvidenceItem(
            doc_id=doc.doc_id,
            section=doc.section,
            page=doc.page,
            kind=doc.kind,
            snippet=doc.text,
        )

    def lookup_rules(self, agenda_type: AgendaType) -> list[dict[str, Any]]:
        """검색 없이 안건 유형 -> KIC 규칙 조항(L1 -> L2 -> L3) 직접 매핑."""
        return self.rule_engine.map_rules_for_agenda(agenda_type)

    @staticmethod
    def calculate_yoy_pct(prev_value: float, curr_value: float) -> float:
        """결정론적 수치 계산기 (LLM 암산 오류 방지)."""
        if prev_value == 0:
            return 0.0
        return round(((curr_value - prev_value) / prev_value) * 100.0, 2)


def evaluate_recall_at_k(
    toolkit: ReadOnlyToolkit,
    query_set: Sequence[tuple[str, set[str]]],
    *,
    k: int = 5,
    prefer_footnotes: bool = True,
) -> RetrievalEvalReport:
    """각주·섹션 질의 세트에서 정답 doc_id가 상위 k개 안에 드는 비율(Recall@K)을 계산한다."""
    total = len(query_set)
    if total == 0:
        return RetrievalEvalReport(k=k, total_queries=0, hits=0, recall_at_k_pct=0.0)

    hits = 0
    missed: list[str] = []
    for query, expected_doc_ids in query_set:
        results = toolkit.search_sections_and_footnotes(
            query, prefer_footnotes=prefer_footnotes, top_k=k
        )
        returned_ids = {item.doc_id for item in results}
        if returned_ids & expected_doc_ids:
            hits += 1
        else:
            missed.append(query)

    return RetrievalEvalReport(
        k=k,
        total_queries=total,
        hits=hits,
        recall_at_k_pct=round((hits / total) * 100.0, 2),
        missed_queries=missed,
    )
