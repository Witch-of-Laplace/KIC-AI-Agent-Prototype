"""TDD tests for staged image-table director extraction (Stages 1+2 + Stage 3 hook)."""

from __future__ import annotations

from kic_proxy_agent.ingest.def14a_parser import ImageRef, ParsedDef14A, parse_def14a
from kic_proxy_agent.ingest.director_extract import (
    DirectorImagePatch,
    DirectorRecord,
    extract_directors,
)


def test_parser_captures_table_cell_and_standalone_section_image_refs() -> None:
    html = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<p>Board overview.</p><div><img src='board_matrix.jpg' alt='Board'/></div>"
        "<table><tr><td><img src='img_only_tbl.jpg' alt='LOGO'/></td></tr></table>"
        "<table><tr><th>Nominee</th><th>Independent</th></tr>"
        "<tr><td>Alice Smith</td><td><img src='tick.jpg' alt='Independent'/></td></tr>"
        "<tr><td>Bob Executive</td><td></td></tr></table></body></html>"
    )
    parsed = parse_def14a(html)
    sec = next(s for s in parsed.sections if s.key == "PROP-1")
    assert [im.src for im in sec.image_refs] == ["board_matrix.jpg", "img_only_tbl.jpg"]
    assert all(im.owner_doc_id == sec.doc_id and im.row is None for im in sec.image_refs)
    assert len(parsed.tables) == 1
    ref = parsed.tables[0].image_refs[0]
    assert (ref.src, ref.alt, ref.row, ref.col, ref.owner_doc_id) == (
        "tick.jpg",
        "Independent",
        1,
        1,
        parsed.tables[0].doc_id,
    )


def test_stage1_indep_column_images_mark_true_and_blank_false_with_negative_guard() -> None:
    html = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Nominee</th><th>Age</th><th>Independent</th></tr>"
        "<tr><td>Alice Smith</td><td>60</td><td><img src='g01_tick.jpg' alt='LOGO'/></td></tr>"
        "<tr><td>Carol Jones</td><td>55</td><td><img src='g02_cross.jpg' alt='Not Independent'/></td></tr>"
        "<tr><td>Bob Executive</td><td>58</td><td></td></tr></table></body></html>"
    )
    ext = extract_directors(parse_def14a(html))
    assert ext.get("Alice Smith").is_independent is True
    assert ext.get("Carol Jones").is_independent is False
    assert ext.get("Bob Executive").is_independent is False

    # 모든 행이 긍정/부정 표식 없는 불투명 이미지로 채워진 경우 독립으로 단정하지 않고 None 보류
    html_opaque_full = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Nominee</th><th>Age</th><th>Independent</th></tr>"
        "<tr><td>Alice Smith</td><td>60</td><td><img src='g01.jpg' alt='LOGO'/></td></tr>"
        "<tr><td>Bob Executive</td><td>58</td><td><img src='g02.jpg' alt='LOGO'/></td></tr>"
        "</table></body></html>"
    )
    ext_o = extract_directors(parse_def14a(html_opaque_full))
    assert ext_o.get("Alice Smith").is_independent is None
    assert ext_o.get("Bob Executive").is_independent is None

    # 모든 행에 이미지가 있어도 명시적 긍정/부정 표식(check/cross)이 있으면 판별한다
    html_explicit_full = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Nominee</th><th>Age</th><th>Independent</th></tr>"
        "<tr><td>Alice Smith</td><td>60</td><td><img src='g01_tick.jpg' alt='LOGO'/></td></tr>"
        "<tr><td>Bob Executive</td><td>58</td><td><img src='g02_cross.jpg' alt='LOGO'/></td></tr>"
        "</table></body></html>"
    )
    ext_e = extract_directors(parse_def14a(html_explicit_full))
    assert ext_e.get("Alice Smith").is_independent is True
    assert ext_e.get("Bob Executive").is_independent is False


def test_stage1_matrix_chair_icon_via_alt_and_legend_src_matching() -> None:
    html_alt = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Director</th><th>Audit Committee</th><th>Compensation Committee</th></tr>"
        "<tr><td>Alice Smith</td><td>&#9679;</td><td><img src='g75.jpg' alt='02_Committee Chair.jpg'/></td></tr>"
        "<tr><td>Bob Jones</td><td><img src='g75.jpg' alt='02_Committee Chair.jpg'/></td><td>&#9679;</td></tr>"
        "<tr><td>Carol Lee</td><td></td><td></td></tr></table></body></html>"
    )
    ext_a = extract_directors(parse_def14a(html_alt))
    assert ext_a.get("Alice Smith").to_extracted_facts()["is_comp_committee_chair"] is True
    bob = ext_a.get("Bob Jones").to_extracted_facts()
    assert bob["is_comp_committee_member"] is True and bob["is_comp_committee_chair"] is False
    assert ext_a.get("Carol Lee").to_extracted_facts()["is_comp_committee_chair"] is False

    html_legend = (
        "<html><body><p><b>Board Committees</b></p>"
        "<table><tr><th>Name</th><th>Audit Committee</th><th>Compensation Committee</th></tr>"
        "<tr><td>Alice Smith</td><td><img src='x11.jpg' alt='LOGO'/></td><td><img src='x22.jpg' alt='LOGO'/></td></tr>"
        "<tr><td>Bob Jones</td><td><img src='x22.jpg' alt='LOGO'/></td><td></td></tr>"
        "<tr><td colspan='3'><img src='x22.jpg'/> Chair <img src='x11.jpg'/> Member</td></tr></table></body></html>"
    )
    ext_b = extract_directors(parse_def14a(html_legend))
    assert ext_b.get("Alice Smith").to_extracted_facts()["is_comp_committee_chair"] is True
    assert ext_b.get("Bob Jones").to_extracted_facts()["is_comp_committee_chair"] is False


def test_stage1_member_only_icon_matrix_and_multi_icon_bio_fallback() -> None:
    html_tsla = (
        "<html><body><p><b>Board Committees</b></p>"
        "<table><tr><th>Name</th><th>Audit Committee</th><th>Compensation Committee</th></tr>"
        "<tr><td>Alice Smith</td><td></td><td><img src='ic_circle.jpg'/></td></tr>"
        "<tr><td>Bob Jones</td><td><img src='ic_circle.jpg'/></td><td></td></tr></table></body></html>"
    )
    ext = extract_directors(parse_def14a(html_tsla))
    assert ext.get("Bob Jones").to_extracted_facts()["is_comp_committee_chair"] is False
    alice = ext.get("Alice Smith").to_extracted_facts()
    assert alice["is_comp_committee_member"] is True and "is_comp_committee_chair" not in alice

    html_multi = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Director</th><th>Audit Committee</th><th>Compensation Committee</th></tr>"
        "<tr><td>Andrea Jung</td><td></td><td><img src='a.jpg' alt='LOGO'/></td></tr>"
        "<tr><td>Alex Gorsky</td><td><img src='b.jpg' alt='LOGO'/></td><td><img src='b.jpg' alt='LOGO'/></td></tr></table>"
        "<p><b>Andrea Jung</b></p><p>Committees: Compensation Committee (Chair)</p>"
        "<p><b>Alex Gorsky</b></p><p>Committees: Audit Committee, Compensation Committee</p></body></html>"
    )
    ext_m = extract_directors(parse_def14a(html_multi))
    assert ext_m.get("Andrea Jung").to_extracted_facts()["is_comp_committee_chair"] is True
    assert ext_m.get("Alex Gorsky").to_extracted_facts()["is_comp_committee_chair"] is False


def test_stage2_exception_prose_and_committee_report_independence() -> None:
    html_exc = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Name</th><th>Age</th></tr><tr><td>Elon Musk</td><td>54</td></tr>"
        "<tr><td>Kimbal Musk</td><td>53</td></tr><tr><td>Ira Ehrenpreis</td><td>56</td></tr>"
        "<tr><td>Joe Gebbia</td><td>44</td></tr></table>"
        "<p><b>Director Independence</b></p><p>The Board determined that with respect to each of its "
        "current members and director nominees, other than Mr. Musk, who is our Chief Executive Officer, "
        "and Mr. Kimbal Musk, who is Mr. Musk’s brother, there are no disqualifying factors, and that each "
        "such member is an “independent director” under Nasdaq rules.</p></body></html>"
    )
    ext = extract_directors(parse_def14a(html_exc))
    assert ext.get("Ira Ehrenpreis").is_independent is True
    assert ext.get("Joe Gebbia").is_independent is True
    assert ext.get("Kimbal Musk").is_independent is False
    assert ext.get("Elon Musk").is_independent is not True

    html_comm = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<table><tr><th>Name</th><th>Age</th></tr><tr><td>Marc Casper</td><td>58</td></tr>"
        "<tr><td>Nelson Chai</td><td>60</td></tr><tr><td>Dion Weisler</td><td>59</td></tr>"
        "<tr><td>Martin Harris</td><td>68</td></tr></table>"
        "<p><b>Corporate Governance</b></p><p>The Board determined that each member of the Audit "
        "Committee and Compensation Committee is independent. Mr. Casper is not an independent director.</p>"
        "<p>The Compensation Committee</p><table><tr><td>Dion Weisler (Chair)</td></tr></table>"
        "<p><b>Audit Report</b></p><p>The Audit Committee</p><p><b>Nelson Chai (Chair)</b></p></body></html>"
    )
    ext_c = extract_directors(parse_def14a(html_comm))
    assert ext_c.get("Marc Casper").is_independent is False
    assert ext_c.get("Dion Weisler").is_independent is True
    assert ext_c.get("Nelson Chai").is_independent is True
    assert ext_c.get("Martin Harris").is_independent is None


def test_stage3_image_fallback_hook_gates_and_verifies_patches() -> None:
    html = (
        "<html><body><p><b>PROPOSAL 1: ELECTION OF DIRECTORS</b></p>"
        "<div><img src='board_chart.jpg' alt='Board Table'/></div>"
        "<table><tr><th>Name</th><th>Age</th></tr><tr><td>Alice Smith</td><td>60</td></tr>"
        "<tr><td>Bob CEO</td><td>55</td></tr></table>"
        "<p>Mr. CEO is not an independent director.</p></body></html>"
    )
    calls: list[tuple[list[str], list[str]]] = []

    class StubFallback:
        def resolve(
            self,
            parsed: ParsedDef14A,
            unresolved: list[DirectorRecord],
            candidate_images: list[ImageRef],
        ) -> list[DirectorImagePatch]:
            calls.append(([r.name for r in unresolved], [im.src for im in candidate_images]))
            return [
                DirectorImagePatch(
                    director_name="Alice Smith",
                    is_independent=True,
                    committees=["Audit"],
                    image_src="board_chart.jpg",
                ),
                DirectorImagePatch(
                    director_name="Bob CEO", is_independent=True, image_src="board_chart.jpg"
                ),
                DirectorImagePatch(
                    director_name="Alice Smith",
                    committees=["Compensation"],
                    committee_chairs=["Compensation"],
                    image_src="fake.jpg",
                ),
            ]

    ext = extract_directors(parse_def14a(html), image_fallback=StubFallback())
    assert len(calls) == 1 and calls[0][1] == ["board_chart.jpg"]
    alice = ext.get("Alice Smith")
    assert alice.is_independent is True and alice.committees == ["Audit"]
    assert "[image:board_chart.jpg]" in alice.sources["is_independent"].section
    assert ext.get("Bob CEO").is_independent is False
    assert "Compensation" not in alice.committees and any("fake.jpg" in w for w in ext.warnings)
