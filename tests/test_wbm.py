"""WBM 저장 페이지 가져오기 테스트. 직접 만든 테스트용 HTML 과 임시 DB 만 사용한다."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import storage
import subscriptions
from collectors.base import CollectionError, CollectionResult, validate_result
from collectors.synthetic import SyntheticCollector, is_test_listing
from collectors.wbm import WbmSavedPageCollector, classify_wbs, parse_german_number, parse_list_html
from config import load_config
from jobs import import_wbm
from jobs.collect import run_collection
from jobs.notify import run_notifications

from tests.test_subscriptions import FakeMailer

FIXTURES = Path(__file__).parent / "fixtures" / "wbm"
BASIC = FIXTURES / "list_basic.html"
SECOND = FIXTURES / "list_second.html"
CONFIG = load_config({"BASE_URL": "https://alerts.example.org", "SECRET_KEY": "test-secret"})
T0 = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)


def at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def parse(path):
    return parse_list_html(path.read_text(encoding="utf-8"))


@pytest.fixture
def conn():
    connection = storage.connect(":memory:")
    storage.init_db(connection)
    yield connection
    connection.close()


def import_files(conn, minutes, *paths):
    collector = WbmSavedPageCollector(paths)
    return run_collection(conn, collector, close_after_missed_runs=2, now=at(minutes)), collector.report


def row(conn, external_id):
    return storage.get_listing_by_external_id(conn, "wbm", external_id)


# --- 값 변환과 WBS 판별 ----------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1.112,13 €", 1112.13),
        ("420,00 €", 420.0),
        ("71,75 m²", 71.75),
        ("ca. 71.75 m²", 71.75),
        ("3", 3.0),
        ("2,5", 2.5),
        ("1.050 €", 1050.0),
        ("auf Anfrage", None),
        ("0", None),
        (None, None),
    ],
)
def test_parse_german_number(text, expected):
    assert parse_german_number(text) == expected


@pytest.mark.parametrize(
    "title, features, expected",
    [
        ("WBS 160/180/220 - Wohnung", [], (True, ("160", "180", "220"), None)),
        ("Nur mit WBS 100", [], (True, ("100",), None)),
        ("Familienwohnung", ["Balkon", "WBS"], (True, (), None)),
        ("WBS-Wohnung", [], (True, (), None)),
        ("Wohnung (ohne WBS)", [], (False, (), None)),
        ("Wohnung", ["kein WBS"], (False, (), None)),
        ("Wohnung, WBS nicht erforderlich", [], (False, (), None)),
        ("Wohnung im Grünen", ["Balkon"], (None, (), "WBS 필요 여부 표시 없음")),
        ("WBS 140 - 2 Zimmer", ["ohne WBS"], (None, (), "WBS 필요/불필요 표시가 서로 모순됨")),
    ],
)
def test_classify_wbs(title, features, expected):
    assert classify_wbs(title, features) == expected


# --- 파싱 ------------------------------------------------------------------------


def test_parse_extracts_fields():
    report = parse(BASIC)
    listing = next(l for l in report.listings if l.external_id == "TEST-1001")

    assert listing.source == "wbm"
    assert listing.title == "WBS 160/180/220 - Helle 3 Zimmer mit Balkon"
    assert listing.address == "Musterweg 1, 13591 Berlin"
    assert listing.postal_code == "13591"
    assert listing.district_raw == "Spandau"
    assert (listing.rent_warm, listing.rent_cold) == (1050.0, None)
    assert (listing.size_m2, listing.rooms) == (70.5, 3.0)
    assert (listing.is_wbs, listing.wbs_categories) == (True, ("160", "180", "220"))
    assert listing.url.startswith("https://www.wbm.de/wohnungen-berlin/angebote/details/")


def test_parse_imports_only_clear_wbs_status_and_reports_the_rest():
    report = parse(BASIC)

    assert [l.external_id for l in report.listings] == ["TEST-1001", "TEST-1002", "TEST-1003", "TEST-1004"]
    assert dict(report.skipped) == {
        "TEST-1005": "WBS 필요 여부 표시 없음",
        "TEST-1006": "WBS 필요/불필요 표시가 서로 모순됨",
        "TEST-1001": "같은 매물 중복",
    }
    assert len(report.errors) == 1 and "필수 값 없음: ID" in report.errors[0][1]
    assert report.items_found == 8


def test_unknown_values_stay_unknown():
    listings = {l.external_id: l for l in parse(BASIC).listings}

    assert listings["TEST-1003"].wbs_categories == ()  # WBS 필요, 등급 미표기
    assert listings["TEST-1003"].rent_warm is None
    assert listings["TEST-1004"].is_wbs is False  # "ohne WBS" 가 명시된 경우만 불필요


def test_parsed_result_passes_common_validation():
    report = parse(BASIC)

    assert validate_result(CollectionResult(listings=report.listings, partial=True), "wbm") == []


def test_empty_list_page_is_valid_and_imports_nothing():
    report = parse(FIXTURES / "list_empty.html")

    assert (report.listings, report.errors, report.items_found) == ([], [], 0)


@pytest.mark.parametrize("name", ["not_wbm.html", "list_broken.html"])
def test_unrecognized_structure_is_an_error(name):
    with pytest.raises(CollectionError):
        parse(FIXTURES / name)


def test_collector_always_returns_partial_result():
    result = WbmSavedPageCollector([BASIC]).collect()

    assert (result.partial, result.complete) == (True, False)


def test_collector_merges_files_without_duplicates():
    collector = WbmSavedPageCollector([BASIC, SECOND])
    result = collector.collect()

    ids = [l.external_id for l in result.listings]
    assert ids == ["TEST-1001", "TEST-1002", "TEST-1003", "TEST-1004", "TEST-2001"]
    assert ("list_second.html: TEST-1001", "다른 파일과 같은 매물") in collector.report.skipped


def test_unreadable_file_is_an_error(tmp_path):
    with pytest.raises(CollectionError):
        WbmSavedPageCollector([tmp_path / "missing.html"]).collect()


# --- DB 반영: 신규, 중복, 부분 목록 ---------------------------------------------------


def test_first_import_stores_listings(conn):
    summary, _ = import_files(conn, 0, BASIC)

    assert len(summary.new_ids) == 4
    assert row(conn, "TEST-1001")["district"] == "Spandau"
    assert row(conn, "TEST-1002")["district"] == "Treptow-Köpenick"
    assert row(conn, "TEST-1005") is None  # WBS 불명확: 가져오지 않음


def test_same_file_twice_creates_no_duplicates(conn):
    import_files(conn, 0, BASIC)
    summary, _ = import_files(conn, 10, BASIC)

    assert summary.new_ids == []
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE source = 'wbm'").fetchone()[0] == 4


def test_partial_import_never_marks_missing_or_closes(conn):
    import_files(conn, 0, BASIC)
    for minutes in (10, 20, 30, 40):
        summary, _ = import_files(conn, minutes, SECOND)  # TEST-1002~1004 가 없는 파일
        assert (summary.missed, summary.closed) == (0, 0)

    for external_id in ("TEST-1002", "TEST-1003", "TEST-1004"):
        listing = row(conn, external_id)
        assert (listing["is_active"], listing["missed_runs"]) == (1, 0)
    assert row(conn, "TEST-1001")["rent_warm"] == 1090.0  # 다시 보인 매물은 갱신
    assert row(conn, "TEST-2001")["first_seen"] == at(10)


def test_structure_error_fails_run_and_keeps_data(conn):
    import_files(conn, 0, BASIC)

    summary, _ = import_files(conn, 10, FIXTURES / "list_broken.html")

    assert summary is None
    last = conn.execute("SELECT status, error FROM collection_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert last["status"] == "failed" and "구조 변경" in last["error"]
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE is_active = 1").fetchone()[0] == 4


def test_wbm_and_synthetic_sources_do_not_affect_each_other(conn):
    run_collection(conn, SyntheticCollector(), 2, now=at(0))
    import_files(conn, 1, BASIC)
    for minutes in (10, 20):
        run_collection(conn, SyntheticCollector(), 2, now=at(minutes))

    assert row(conn, "TEST-1001")["missed_runs"] == 0
    synthetic = storage.get_listing_by_external_id(conn, "synthetic", "SYN-1001")
    assert (synthetic["is_active"], synthetic["missed_runs"]) == (1, 0)


def test_wbm_listings_are_real_not_test_listings(conn):
    import_files(conn, 0, BASIC)
    listing = row(conn, "TEST-1001")

    assert not is_test_listing(listing["source"], listing["url"])


# --- 알림 연동 -------------------------------------------------------------------------


def test_new_wbm_listing_is_notified_after_first_import(conn):
    import_files(conn, 0, BASIC)  # 첫 가져오기는 기준: 알림 없음
    signup = FakeMailer()
    subscriptions.request_subscription(
        conn, signup, CONFIG, "person@example.org", ["Lichtenberg", "Spandau"], ["140"], now=T0 + timedelta(minutes=5)
    )
    token = parse_qs(urlparse(signup.last_link("/confirm")).query)["token"][0]
    subscriptions.confirm_subscription(conn, token, now=T0 + timedelta(minutes=5))
    mailer = FakeMailer()

    assert run_notifications(conn, mailer, CONFIG, now=at(6)).emails == 0

    import_files(conn, 10, SECOND)
    summary = run_notifications(conn, mailer, CONFIG, now=at(11))

    assert summary.emails == 1
    body = mailer.sent[0][2]
    assert "WBS 140 - 2,5 Zimmer nahe Park" in body
    assert "Lichtenberg (Hohenschönhausen)" in body
    assert "https://www.wbm.de/wohnungen-berlin/angebote/details/" in body
    assert "[테스트 매물]" not in body
    assert "Helle 3 Zimmer" not in body  # 기존 매물은 다시 보내지 않음


# --- 명령어 --------------------------------------------------------------------------


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return path


def test_dry_run_does_not_touch_database(temp_db, capsys):
    code = import_wbm.main(["--dry-run", str(BASIC)])

    out = capsys.readouterr().out
    assert code == import_wbm.EXIT_ITEM_ERRORS  # 필수 값 오류 1건
    assert "가져올 매물 4건, 건너뜀 3건, 오류 1건" in out
    assert "TEST-1005: WBS 필요 여부 표시 없음" in out
    assert "관리비 제외 미확인" in out
    assert not temp_db.exists()


def test_cli_import_without_notify(temp_db, capsys):
    assert import_wbm.main(["--no-notify", str(SECOND)]) == import_wbm.EXIT_OK

    assert "신규 2건" in capsys.readouterr().out
    conn = storage.connect(temp_db)
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 2
    conn.close()


def test_cli_structure_error_exit_code(temp_db, capsys):
    assert import_wbm.main(["--no-notify", str(FIXTURES / "not_wbm.html")]) == import_wbm.EXIT_STRUCTURE

    assert "가져오기 실패" in capsys.readouterr().out
    conn = storage.connect(temp_db)
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0
    conn.close()


def test_cli_runs_notifications_in_console_mode(temp_db, monkeypatch, capsys):
    import jobs.notify as notify_job

    console = FakeMailer(delivers=False)
    monkeypatch.setattr(notify_job, "create_mailer", lambda config: console)

    assert import_wbm.main([str(SECOND)]) == import_wbm.EXIT_OK
    assert console.sent == []  # 구독자 없음, 첫 가져오기는 기준



# --- WBS 범위 표기 --------------------------------------------------------------------


def list_page(*items):
    """테스트용 WBM 목록 HTML (직접 만든 구조, 가상 내용)."""
    body = "".join(
        f'''<div class="row openimmo-search-list-item" data-id="{id_}">
          <div class="area">{area}</div>
          <h2 class="imageTitle">{title}</h2>
          <div class="address">Testweg 1, 10115 Berlin</div>
          <ul class="check-property-list">{"".join(f"<li>{f}</li>" for f in features)}</ul>
          <a class="immo-button-cta" href="/wohnungen-berlin/angebote/details/{id_.lower()}/">Ansehen</a>
        </div>'''
        for id_, title, area, features in items
    )
    return f'<div class="tx-openimmo"><div class="m-tabs__content">{body}</div></div>'


def test_range_title_is_imported_as_wbs_without_confirmed_grades():
    report = parse_list_html(list_page(
        ("R-1", "WBS 100-220 - Neubau 2 Zimmer", "Mitte", ["WBS"]),
        ("R-2", "WBS 140–180 Wohnung", "Mitte", []),
        ("R-3", "WBS 200 Wohnung", "Mitte", []),
        ("L-1", "WBS 160/180/220 - 3 Zimmer", "Mitte", []),
    ))

    listings = {l.external_id: l for l in report.listings}
    assert {k: (v.is_wbs, v.wbs_categories) for k, v in listings.items()} == {
        "R-1": (True, ()),
        "R-2": (True, ()),
        "R-3": (True, ()),
        "L-1": (True, ("160", "180", "220")),
    }
    noted = dict(report.notes)
    assert set(noted) == {"R-1", "R-2", "R-3"}
    assert "범위 표기" in noted["R-1"] and "지원하지 않는 등급 200" in noted["R-3"]


def test_dry_run_prints_grade_notes(tmp_path, capsys):
    page = tmp_path / "ranges.html"
    page.write_text(list_page(("R-1", "WBS 100-220 - Neubau", "Mitte", ["WBS"])), encoding="utf-8")

    assert import_wbm.main(["--dry-run", str(page)]) == import_wbm.EXIT_OK

    out = capsys.readouterr().out
    assert "[참고]" in out and "범위 표기" in out
    assert "WBS 등급 미표기" in out
