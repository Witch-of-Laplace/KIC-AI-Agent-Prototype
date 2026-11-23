"""EDGAR 수집 실행 명령 (로컬 PC에서 실행).

    uv run python -m kic_proxy_agent.ingest 320193 1045810 789019

- .env 또는 환경 변수 SEC_USER_AGENT="이름 이메일" 필요
- 원문은 data/cache/edgar/ 에 저장되고, 다시 실행하면 캐시를 쓴다
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import EdgarClient, EdgarError
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider


def _load_dotenv(path: Path = Path(".env")) -> None:
    """SEC_USER_AGENT만 .env에서 읽는다 (값은 출력하지 않음)."""
    if "SEC_USER_AGENT" in os.environ or not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "SEC_USER_AGENT":
            os.environ["SEC_USER_AGENT"] = value.strip().strip('"').strip("'")


def main(argv: list[str] | None = None, client: EdgarClient | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC EDGAR DEF 14A 수집")
    parser.add_argument("ciks", nargs="+", help="수집할 회사 CIK (숫자)")
    args = parser.parse_args(argv)

    try:
        _load_dotenv()
        provider = EdgarSecProvider(client or EdgarClient())
    except (EdgarError, OSError, UnicodeDecodeError) as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 2

    failed = 0
    for cik in args.ciks:
        try:
            bundle = provider.fetch_meeting(cik)
            extra = provider.find_additional_filings(bundle.meeting_id)
            print(
                f"[OK] {bundle.cik} {bundle.company_name} ({bundle.ticker or '-'}) | "
                f"DEF 14A {bundle.filing_hash[:12]}… | 추가 공시 {len(extra)}건 | {bundle.filing_url}"
            )
        except (EdgarError, LookupError, ValueError, KeyError, OSError) as e:
            failed += 1
            print(f"[실패] {cik}: {e}", file=sys.stderr)
    print(f"네트워크 요청 {provider.client.network_calls}회 (캐시 적중분 제외)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
