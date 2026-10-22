import json

import pytest

from collectors import get_collector
from collectors.base import CollectionError, CollectionResult, Listing, validate_result
from collectors.synthetic import SyntheticCollector
from collectors.wbs import extract_wbs_categories
from districts import BEZIRKE, normalize_district


def listing(**overrides):
    values = dict(source="s", external_id="1", url="https://example.org/1", title="t", is_wbs=True)
    values.update(overrides)
    return Listing(**values)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("WBS 160/180/220 - Wohnkomfort pur", ("160", "180", "220")),
        ("Nur mit WBS 100", ("100",)),
        ("WBS-140 und 160 erforderlich", ("140", "160")),
        ("wbs 220, 180", ("180", "220")),
        ("WBS erforderlich", ()),
        ("3 Zimmer, 120 m², ohne WBS", ()),
        ("WBS 999", ()),
        ("", ()),
        (None, ()),
        # 나열형은 그대로
        ("WBS 160 / 180 / 220", ("160", "180", "220")),
        ("WBS 100, 140 oder 160", ("100", "140", "160")),
        # 범위형은 펼치지 않고 등급 미표기
        ("WBS 100-220", ()),
        ("WBS 140–180", ()),
        ("WBS 140—180", ()),
        ("WBS 100 bis 160", ()),
        ("WBS 100/140-180", ()),
        # 지원하지 않는 등급(200 포함)이 섞이면 등급 미표기
        ("WBS 200", ()),
        ("WBS 140/200", ()),
        ("WBS 100-200", ()),
        # 한쪽 범위
        ("WBS bis 180", ()),
        ("WBS ab 140", ()),
        # 면적·방·연도 숫자를 등급으로 오인하지 않음
        ("WBS 160 - 120 m²", ("160",)),
        ("WBS 140 - 100 qm Neubau", ("140",)),
        ("WBS 140 - 650 € warm", ("140",)),
        ("WBS 140 - 2 Zimmer", ("140",)),
        ("WBS 140 - 2026 bezugsfertig", ("140",)),
        ("WBS 1400", ()),
    ],
)
def test_extract_wbs_categories(text, expected):
    assert extract_wbs_categories(text) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Mitte", "Mitte"),
        ("Treptow", "Treptow-Köpenick"),
        ("  treptow-köpenick ", "Treptow-Köpenick"),
        ("Treptow–Köpenick", "Treptow-Köpenick"),
        ("Staaken", "Spandau"),
        ("Berlin-Kreuzberg", "Friedrichshain-Kreuzberg"),
        ("Neu-Hohenschönhausen", "Lichtenberg"),
        ("Berlin", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_district(raw, expected):
    assert normalize_district(raw) == expected


def test_every_bezirk_normalizes_to_itself():
    assert [normalize_district(b) for b in BEZIRKE] == list(BEZIRKE)


def test_valid_result_has_no_errors():
    result = CollectionResult(listings=[listing(wbs_categories=("140",))], complete=True)

    assert validate_result(result, "s") == []


@pytest.mark.parametrize(
    "result, message",
    [
        (CollectionResult(listings=[listing()], complete=False), "complete=False"),
        (CollectionResult(listings=[listing(source="x")], complete=True), "source"),
        (CollectionResult(listings=[listing(external_id="")], complete=True), "external_id"),
        (CollectionResult(listings=[listing(url="/relative")], complete=True), "절대 주소"),
        (CollectionResult(listings=[listing(), listing()], complete=True), "중복"),
        (CollectionResult(listings=[listing(rent_warm=0)], complete=True), "rent_warm"),
        (CollectionResult(listings=[listing(wbs_categories=("150",))], complete=True), "WBS 등급"),
        (
            CollectionResult(listings=[listing(is_wbs=False, wbs_categories=("140",))], complete=True),
            "is_wbs=False",
        ),
    ],
)
def test_invalid_results_are_reported(result, message):
    errors = validate_result(result, "s")

    assert any(message in error for error in errors), errors


def test_synthetic_fixture_is_valid():
    collector = get_collector("synthetic")
    result = collector.collect()

    assert validate_result(result, collector.name) == []
    assert len(result.listings) >= 5
    assert any(not l.is_wbs for l in result.listings)
    assert any(l.is_wbs and not l.wbs_categories for l in result.listings)


def test_synthetic_categories_match_title():
    for item in SyntheticCollector().collect().listings:
        assert item.wbs_categories == extract_wbs_categories(item.title)


def test_synthetic_collector_reports_unreadable_file(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(CollectionError):
        SyntheticCollector(path).collect()


def test_synthetic_collector_rejects_unknown_fields(tmp_path):
    path = tmp_path / "listings.json"
    path.write_text(
        json.dumps({"complete": True, "listings": [{"external_id": "1", "unknown": 1}]}),
        encoding="utf-8",
    )

    with pytest.raises(CollectionError):
        SyntheticCollector(path).collect()


def test_unknown_collector_name():
    with pytest.raises(ValueError, match="synthetic"):
        get_collector("nope")


def test_partial_result_skips_completeness_check_but_still_validates_listings():
    assert validate_result(CollectionResult(listings=[listing()], partial=True), "s") == []
    errors = validate_result(CollectionResult(listings=[listing(url="")], partial=True), "s")
    assert any("url" in error for error in errors)


def test_result_cannot_be_both_complete_and_partial():
    errors = validate_result(CollectionResult(listings=[], complete=True, partial=True), "s")

    assert any("함께" in error for error in errors)



@pytest.mark.parametrize(
    "text, fragment",
    [
        ("WBS 100-220", "범위 표기"),
        ("WBS 100 bis 160", "범위 표기"),
        ("WBS 200", "지원하지 않는 등급 200"),
        ("WBS bis 180", "한쪽 범위"),
    ],
)
def test_unconfirmed_grades_are_explained(text, fragment):
    from collectors.wbs import analyze_wbs

    categories, note = analyze_wbs(text)

    assert categories == ()
    assert fragment in note and "등급 미표기" in note


@pytest.mark.parametrize("text", ["WBS 160/180/220", "WBS erforderlich", "Wohnung ohne WBS", ""])
def test_confirmed_or_absent_grades_have_no_note(text):
    from collectors.wbs import analyze_wbs

    assert analyze_wbs(text)[1] is None


def test_wbs_200_is_not_a_supported_category():
    """berlin.de 공식 안내의 등급은 100/140/160/180/220 (2026-10-22 확인). 200 은 근거 없음."""
    from collectors.base import WBS_CATEGORIES

    assert WBS_CATEGORIES == ("100", "140", "160", "180", "220")
