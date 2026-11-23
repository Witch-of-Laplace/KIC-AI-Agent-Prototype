"""Block 7 Investigator & Block 9 Auditor용 읽기 전용 도구 모음.

기획서 p.6 보안 원칙:
- 모든 도구는 읽기 전용(Read-Only)이며 외부 상태 변경이나 투표 제출 권한이 없다.
- 위임장 원문은 '핵심 표·각주 우선 + 섹션 하이브리드 검색'으로 반환하고, 반드시 doc_id를 붙인다.
"""

from __future__ import annotations

from typing import Any

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import AgendaType, DocumentChunk, EvidenceItem, MeetingBundle


class ReadOnlyToolkit:
    """안건 탐색과 검증을 위한 읽기 전용 도구 집합."""

    def __init__(self, meeting: MeetingBundle, rule_engine: RuleEngine) -> None:
        self.meeting = meeting
        self.rule_engine = rule_engine
        self._docs_by_id: dict[str, DocumentChunk] = {d.doc_id: d for d in meeting.documents}

    def get_valid_doc_ids(self) -> set[str]:
        return set(self._docs_by_id.keys())

    def get_documents_by_ids(self, doc_ids: list[str]) -> list[EvidenceItem]:
        """지정된 원문 ID 목록을 EvidenceItem으로 반환."""
        items: list[EvidenceItem] = []
        for doc_id in doc_ids:
            doc = self._docs_by_id.get(doc_id)
            if doc:
                items.append(
                    EvidenceItem(
                        doc_id=doc.doc_id,
                        section=doc.section,
                        page=doc.page,
                        kind=doc.kind,
                        snippet=doc.text,
                    )
                )
        return items

    def search_sections_and_footnotes(
        self,
        query: str,
        *,
        prefer_footnotes: bool = True,
        top_k: int = 3,
    ) -> list[EvidenceItem]:
        """핵심 표·각주 우선 + 키워드/섹션 검색 (추후 pgvector 하이브리드 검색으로 고도화)."""
        tokens = [t.lower() for t in query.replace(",", " ").split() if len(t) >= 2]
        scored: list[tuple[float, DocumentChunk]] = []

        for doc in self.meeting.documents:
            haystack = f"{doc.section} {doc.text}".lower()
            hits = sum(1 for tok in tokens if tok in haystack)
            if hits == 0:
                continue
            boost = 0.5 if (prefer_footnotes and doc.kind in ("footnote", "table")) else 0.0
            scored.append((hits + boost, doc))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [
            EvidenceItem(
                doc_id=doc.doc_id,
                section=doc.section,
                page=doc.page,
                kind=doc.kind,
                snippet=doc.text,
            )
            for _, doc in scored[:top_k]
        ]

    def lookup_rules(self, agenda_type: AgendaType) -> list[dict[str, Any]]:
        """검색 없이 안건 유형 -> KIC 규칙 조항(L1 -> L2 -> L3) 직접 매핑."""
        return self.rule_engine.map_rules_for_agenda(agenda_type)

    @staticmethod
    def calculate_yoy_pct(prev_value: float, curr_value: float) -> float:
        """결정론적 수치 계산기 (LLM 암산 오류 방지)."""
        if prev_value == 0:
            return 0.0
        return round(((curr_value - prev_value) / prev_value) * 100.0, 2)
