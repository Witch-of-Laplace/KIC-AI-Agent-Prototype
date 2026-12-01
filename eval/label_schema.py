"""이슈 #9: 추출 정답 라벨(보수 표·각주·이사 겸직·출석) + 각주 질의 세트 스키마·검증기.

`data/labels/`에 동결하는 JSON 정답 파일 형식을 정의하고,
#13(보수 표 추출 >= 95%)·#14(이사 겸직·출석 추출 >= 95%)·#18(각주 Recall@5 >= 90%) 검증에 공용으로 쓴다.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from kic_proxy_agent.schemas import normalize_cik


def _norm_name(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return " ".join(folded.lower().split())


class CompLabel(BaseModel):
    """보수 표(SCT) PEO 추출 정답 1건 (#9·#13; TSLA '—' 등 원문 무값은 None 허용)."""

    cik: str
    year: int = Field(ge=2000, le=2100)
    peo_name: str
    peo_total_usd: float | None = Field(default=None, ge=0.0)
    peo_prev_total_usd: float | None = Field(default=None, ge=0.0)
    table_doc_id: str | None = None
    footnote_doc_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _norm(self) -> CompLabel:
        self.cik = normalize_cik(self.cik)
        return self


class DirectorLabel(BaseModel):
    """이사 겸직·출석·보수위원장 추출 정답 1건 (#9·#14)."""

    cik: str
    year: int = Field(ge=2000, le=2100)
    director_name: str
    outside_boards: int | None = Field(default=None, ge=0)
    attendance_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    attendance_below_75: bool | None = None
    is_independent: bool | None = None
    is_comp_committee_chair: bool | None = None
    source_doc_id: str | None = None

    @model_validator(mode="after")
    def _norm(self) -> DirectorLabel:
        self.cik = normalize_cik(self.cik)
        return self


class FootnoteQueryLabel(BaseModel):
    """각주·섹션 검색 정답 질의 1건 (#9·#18 Recall@5 측정용)."""

    query_id: str
    cik: str
    year: int = Field(ge=2000, le=2100)
    query: str
    expected_doc_ids: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _norm(self) -> FootnoteQueryLabel:
        self.cik = normalize_cik(self.cik)
        return self


class ExtractionLabelSet(BaseModel):
    """`data/labels/`에 동결 저장하는 전체 추출·검색 정답 세트 (#9)."""

    version: str = "0.1.0"
    verified_by_human: bool = True
    comp_labels: list[CompLabel] = Field(default_factory=list)
    director_labels: list[DirectorLabel] = Field(default_factory=list)
    footnote_queries: list[FootnoteQueryLabel] = Field(default_factory=list)


def save_label_set(labels: ExtractionLabelSet, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(labels.model_dump_json(indent=2), encoding="utf-8")


def load_label_set(path: Path) -> ExtractionLabelSet:
    return ExtractionLabelSet.model_validate_json(path.read_text(encoding="utf-8"))


def score_comp_extraction(
    labels: list[CompLabel],
    predictions: dict[tuple[str, int], float | None],
    *,
    tolerance_usd: float = 1000.0,
    target_pct: float = 95.0,
) -> dict[str, Any]:
    """#13 완료 기준: 추출 PEO Total이 정답과 tolerance_usd($1,000) 이내 일치 비율 >= 95%."""
    norm_preds = {(normalize_cik(k[0]), k[1]): v for k, v in predictions.items()}
    total = len(labels)
    correct = 0
    for lb in labels:
        key = (lb.cik, lb.year)
        if key not in norm_preds:
            continue
        pred = norm_preds[key]
        if lb.peo_total_usd is None:
            if pred is None:
                correct += 1
        elif pred is not None and abs(float(pred) - lb.peo_total_usd) <= tolerance_usd:
            correct += 1
    acc = round(correct / total * 100.0, 2) if total else 0.0
    return {
        "total": total,
        "correct": correct,
        "accuracy_pct": acc,
        "target_pct": target_pct,
        "meets_target": total > 0 and acc >= target_pct,
    }


def score_director_extraction(
    labels: list[DirectorLabel],
    predictions: dict[tuple[str, int, str], dict[str, Any]],
    *,
    target_pct: float = 95.0,
) -> dict[str, Any]:
    """#14 완료 기준: 라벨된 이사 겸직 수·출석(<75%) 판정 일치 비율 >= 95%."""
    norm_preds = {(normalize_cik(k[0]), k[1], _norm_name(k[2])): v for k, v in predictions.items()}
    core = ("outside_boards", "attendance_below_75")
    fields = (*core, "is_independent", "is_comp_committee_chair")
    f_tot = dict.fromkeys(fields, 0)
    f_hit = dict.fromkeys(fields, 0)
    total = len(labels)
    correct = 0
    for lb in labels:
        key = (lb.cik, lb.year, _norm_name(lb.director_name))
        pred = norm_preds.get(key)
        ok = pred is not None
        for fname in fields:
            expected = getattr(lb, fname)
            if expected is None:
                continue
            f_tot[fname] += 1
            actual = pred.get(fname) if pred is not None else None
            if (
                pred is not None
                and actual == expected
                and isinstance(actual, bool) is isinstance(expected, bool)
            ):
                f_hit[fname] += 1
            elif fname in core:
                ok = False
        if ok:
            correct += 1
    acc = round(correct / total * 100.0, 2) if total else 0.0
    field_acc = {k: round(f_hit[k] / f_tot[k] * 100.0, 2) for k in fields if f_tot[k] > 0}
    return {
        "total": total,
        "correct": correct,
        "accuracy_pct": acc,
        "target_pct": target_pct,
        "meets_target": total > 0 and acc >= target_pct,
        "field_accuracy": field_acc,
    }
