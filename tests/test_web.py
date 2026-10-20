import re
from dataclasses import replace

import pytest

import storage
from collectors.base import CollectionResult, Listing
from collectors.synthetic import SyntheticCollector
from config import load_config
from jobs.collect import run_collection
from web.app import create_app


def ids_in(response):
    """응답에 표시된 합성 매물 ID를 반환한다."""
    html = response.get_data(as_text=True)
    return {i.lower() for i in re.findall(r'data-listing="(SYN-\d+)"', html)}


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    conn = storage.connect(path)
    storage.init_db(conn)
    run_collection(conn, SyntheticCollector(), close_after_missed_runs=2, now="2026-10-20T08:00:00+00:00")
    conn.close()
    return path


@pytest.fixture
def client(db_path):
    config = replace(load_config({}), database_path=db_path)
    return create_app(config).test_client()


ALL_WBS = {"syn-1001", "syn-1002", "syn-1003", "syn-1004", "syn-1006"}


def test_default_shows_only_wbs_listings(client):
    response = client.get("/")

    assert response.status_code == 200
    assert ids_in(response) == ALL_WBS


def test_all_flag_includes_non_wbs_listings(client):
    assert ids_in(client.get("/?all=1")) == ALL_WBS | {"syn-1005"}


def test_district_filter(client):
    assert ids_in(client.get("/?district=Spandau")) == {"syn-1001"}
    assert ids_in(client.get("/?district=Spandau&district=Lichtenberg")) == {"syn-1001", "syn-1003"}
    assert ids_in(client.get("/?district=unknown")) == {"syn-1006"}


def test_wbs_filter_does_not_assign_unknown_category(client):
    assert ids_in(client.get("/?wbs=140")) == {"syn-1003"}
    assert ids_in(client.get("/?wbs=180")) == {"syn-1001", "syn-1006"}
    assert ids_in(client.get("/?wbs=unknown")) == {"syn-1004"}
    assert ids_in(client.get("/?wbs=100&wbs=unknown")) == {"syn-1002", "syn-1004"}


def test_category_filter_does_not_match_partial_numbers(db_path):
    conn = storage.connect(db_path)
    rows = storage.list_active_listings(conn, wbs_categories=["10"])
    conn.close()

    assert rows == []


def test_combined_filters(client):
    assert ids_in(client.get("/?district=Spandau&wbs=140")) == set()
    assert ids_in(client.get("/?district=Treptow-K%C3%B6penick&wbs=100")) == {"syn-1002"}


def test_invalid_filter_values_are_ignored(client):
    assert ids_in(client.get("/?district=Atlantis&wbs=999")) == ALL_WBS


def test_listing_details_are_rendered(client):
    html = client.get("/?district=Spandau").get_data(as_text=True)

    assert "WBS 160" in html and "WBS 180" in html and "WBS 220" in html
    assert "1.050 €" in html
    assert "70,5 m²" in html


def test_unknown_category_is_labelled(client):
    html = client.get("/?wbs=unknown").get_data(as_text=True)

    assert "등급 미표기" in html
    assert "WBS 100" not in re.sub(r"<form.*?</form>", "", html, flags=re.S)


def test_raw_district_is_shown_when_normalized_differs(client):
    html = client.get("/?district=Treptow-K%C3%B6penick").get_data(as_text=True)

    assert "Treptow-Köpenick" in html
    assert "(Treptow)" in html


def test_closed_listings_are_hidden(db_path, client):
    conn = storage.connect(db_path)
    conn.execute("UPDATE listings SET is_active = 0 WHERE external_id = 'SYN-1001'")
    conn.commit()
    conn.close()

    assert "syn-1001" not in ids_in(client.get("/"))


def test_synthetic_listings_are_marked_and_have_no_source_link(client):
    html = client.get("/").get_data(as_text=True)

    assert "개발용 합성 매물" in html
    assert "테스트 매물" in html
    assert "원본 없음 (테스트)" in html
    assert "example.org" not in html


def seed_one(tmp_path, url, source="x"):
    path = tmp_path / "one.db"
    conn = storage.connect(path)
    storage.init_db(conn)

    class Collector:
        name = source

        def collect(self):
            listing = Listing(source=source, external_id="1", url=url, title="WBS 140 - Test", is_wbs=True)
            return CollectionResult(listings=[listing], complete=True)

    run_collection(conn, Collector(), close_after_missed_runs=2)
    conn.close()
    return create_app(replace(load_config({}), database_path=path)).test_client()


def test_real_source_listing_has_source_link_and_no_notice(tmp_path):
    html = seed_one(tmp_path, "https://landlord.test/angebote/1").get("/").get_data(as_text=True)

    assert 'href="https://landlord.test/angebote/1"' in html
    assert 'rel="noopener noreferrer"' in html
    assert "개발용 합성 매물" not in html


def test_example_domain_from_any_source_is_treated_as_test(tmp_path):
    html = seed_one(tmp_path, "https://www.example.com/1").get("/").get_data(as_text=True)

    assert "원본 없음 (테스트)" in html
    assert 'href="https://www.example.com/1"' not in html


def test_listing_text_is_escaped(tmp_path):
    path = tmp_path / "app.db"
    conn = storage.connect(path)
    storage.init_db(conn)

    class Collector:
        name = "x"

        def collect(self):
            listing = Listing(
                source="x", external_id="1", url="https://example.org/1",
                title="<script>alert(1)</script>", is_wbs=True,
            )
            return CollectionResult(listings=[listing], complete=True)

    run_collection(conn, Collector(), close_after_missed_runs=2)
    conn.close()
    client = create_app(replace(load_config({}), database_path=path)).test_client()

    html = client.get("/").get_data(as_text=True)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_empty_database_shows_empty_state(tmp_path):
    client = create_app(replace(load_config({}), database_path=tmp_path / "empty.db")).test_client()

    html = client.get("/").get_data(as_text=True)

    assert "조건에 맞는 매물이 없습니다" in html
