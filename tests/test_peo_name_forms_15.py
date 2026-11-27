"""이슈 #13/#15: XBRL ecd:PeoName·IndividualAxis 멤버 이름과 SCT 이름 칸 맞추기 (2026 DEF 14A 원문 그대로)."""

import pytest

from kic_proxy_agent.ingest.comp_extract import peo_name_matches

APD_MENEZES = (
    "Reflects compensation for our Chief Executive Officer, Eduardo Menezes, who served as our "
    "Principal Executive Officer (“PEO”) from February 7, 2025 until the end of fiscal 2025."
)
APD_GHASEMI = (
    "Reflects compensation for our former Chief Executive Officer, Seifi Ghasemi, who served as "
    "our PEO from October 1, 2024 until February 6, 2025."
)


@pytest.mark.parametrize(
    ("peo_name", "row_name", "same"),
    [
        # HSY (CIK 47111): SCT 이름 칸이 "경칭 + 성"만, PeoName·멤버 이름은 전체 이름
        ("Michele Buck (former)", "Ms. Buck Special Advisor; Former Chairman of the Board", True),
        ("Kirk Tanner", "Mr. Tanner President and CEO", True),
        ("Kirk Tanner", "Mr. Voskuil Senior Vice President, CFO", False),
        ("Michele Buck (former)", "Mr. Tanner President and CEO", False),
        # APD (CIK 2969): PeoName이 이름이 아니라 설명 문장
        (APD_MENEZES, "Eduardo Menezes Chief Executive Officer", True),
        (APD_GHASEMI, "Seifi Ghasemi Former Chairman, President and Chief Executive Officer", True),
        (APD_MENEZES, "Seifi Ghasemi Former Chairman, President and Chief Executive Officer", False),
        (APD_MENEZES, "Melissa N. Schaeffer Executive Vice President and Chief Financial Officer",
         False),
        # 기존 형태는 그대로
        ("Mr. Ricks", "David A. Ricks Chair and Chief Executive Officer", True),
        ("Lisa Su", "Lisa T. Su Chair, President and Chief Executive Officer", True),
    ],
)  # fmt: skip
def test_peo_name_forms(peo_name: str, row_name: str, same: bool) -> None:
    assert peo_name_matches(peo_name, row_name) is same
