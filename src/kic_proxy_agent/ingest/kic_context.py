"""KIC 캐시(13F·N-PX·8-K 5.07)를 읽어 EdgarSecProvider 주입값으로 만든다 (사전 Tier 입력 #16).

`ingest kic`가 남긴 `13f_*.json`·`npx_*.json`과 `ingest vote-results`가 남긴
`vote_results/{cik}.json`을 그대로 읽는다. 네트워크는 쓰지 않는다. 폴더나 파일이 없으면
해당 값은 None(주입 안 함)이고, 기간 거르기(13F 45일 시차·지지율 548일·작년 N-PX)는
`connect_pretier_inputs`·`prior_votes_for_bundle`가 주총일 기준으로 한다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kic_proxy_agent.schemas import HoldingRecord, MeetingVoteResult, NpxVoteRecord

DEFAULT_KIC_DIR = Path("data/cache/kic")


@dataclass
class KicContext:
    holdings: list[HoldingRecord] | None = None
    npx_records: list[NpxVoteRecord] | None = None
    vote_results: list[MeetingVoteResult] | None = None
    sources: dict[str, int] = field(default_factory=dict)  # 종류 -> 읽은 파일 수

    def provider_kwargs(self) -> dict[str, Any]:
        """EdgarSecProvider(**kwargs)에 넘길 값 (없는 종류는 넘기지 않는다)."""
        out: dict[str, Any] = {}
        if self.holdings is not None:
            out["holdings"] = self.holdings
        if self.npx_records is not None:
            out["npx_records"] = self.npx_records
        if self.vote_results is not None:
            out["vote_results"] = self.vote_results
        return out

    def describe(self) -> str:
        n = lambda v: "-" if v is None else str(len(v))
        return (
            f"KIC 캐시: 13F {n(self.holdings)}행({self.sources.get('13f', 0)}분기) · "
            f"N-PX {n(self.npx_records)}건 · 8-K 5.07 {n(self.vote_results)}건"
            f"({self.sources.get('vote_results', 0)}곳)"
        )


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_kic_context(kic_dir: Path | None) -> KicContext:
    """kic_dir가 None이거나 없으면 빈 KicContext (주입 없음 = 기존 동작)."""
    ctx = KicContext()
    if kic_dir is None or not kic_dir.is_dir():
        return ctx
    f13 = sorted(kic_dir.glob("13f_*.json"))
    if f13:
        ctx.holdings = [HoldingRecord.model_validate(r) for p in f13 for r in _read(p)["holdings"]]
        ctx.sources["13f"] = len(f13)
    npx = sorted(kic_dir.glob("npx_*.json"))
    if npx:
        ctx.npx_records = [
            NpxVoteRecord.model_validate(r) for p in npx for r in _read(p).get("records", [])
        ]
        ctx.sources["npx"] = len(npx)
    vr = sorted((kic_dir / "vote_results").glob("*.json"))
    if vr:
        ctx.vote_results = [
            MeetingVoteResult.model_validate(r) for p in vr for r in _read(p).get("results", [])
        ]
        ctx.sources["vote_results"] = len(vr)
    return ctx
