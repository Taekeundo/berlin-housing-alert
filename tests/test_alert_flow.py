"""이메일 알림 전체 흐름: 실제 명령어(jobs.import_wbm, jobs.notify)와 console 메일 발송기로 검증한다.

- 임시 DB 와 임시 outbox 만 사용한다 (환경변수로 지정). 실제 메일은 보내지 않는다.
- 알림 대기열은 가져오기 단계가 아니라 jobs.notify 실행 시점에 만들어진다 (run_notifications).
  그래서 "가져오기 → 대기열 없음 → notify → 대기열 생성·발송" 순서로 확인한다.
- 구독자는 모두 가상 주소(@example.org)다.
"""

import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import storage
import subscriptions
from config import load_config
from jobs import import_wbm, notify

from tests.test_subscriptions import FakeMailer

FIXTURES = Path(__file__).parent / "fixtures" / "wbm"
BASE_URL = "https://alerts.example.org"

SUBSCRIBERS = {
    "match@example.org": (["Lichtenberg"], ["140"]),
    "other-district@example.org": (["Mitte"], ["140"]),
    "other-grade@example.org": (["Lichtenberg"], ["180"]),
    "unknown-grade@example.org": (["Lichtenberg"], ["unknown"]),
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    outbox = tmp_path / "outbox"
    for name, value in {
        "DATABASE_PATH": str(db),
        "MAIL_MODE": "console",
        "MAIL_CONSOLE_OUTBOX": str(outbox),
        "BASE_URL": BASE_URL,
        "SECRET_KEY": "test-secret",
    }.items():
        monkeypatch.setenv(name, value)
    return db, outbox


def db_rows(db, sql, *params):
    conn = storage.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def queue(db):
    return {
        (row["email"], row["external_id"]): row["status"]
        for row in db_rows(
            db,
            "SELECT s.email, l.external_id, n.status FROM notifications n "
            "JOIN subscribers s ON s.id = n.subscriber_id JOIN listings l ON l.id = n.listing_id",
        )
    }


def outbox_files(outbox):
    return sorted(outbox.iterdir()) if outbox.exists() else []


def create_confirmed_subscribers(db):
    config = load_config()
    conn = storage.connect(db)
    storage.init_db(conn)
    signup = FakeMailer()
    for email, (districts, categories) in SUBSCRIBERS.items():
        subscriptions.request_subscription(conn, signup, config, email, districts, categories)
        token = parse_qs(urlparse(signup.last_link("/confirm")).query)["token"][0]
        assert subscriptions.confirm_subscription(conn, token)["status"] == "active"
    conn.close()


def write_range_page(tmp_path):
    """범위 표기 신규 매물 1건이 든 테스트용 WBM 목록 HTML (직접 만든 구조, 가상 내용)."""
    page = tmp_path / "range.html"
    page.write_text(
        '<div class="tx-openimmo"><div class="row openimmo-search-list-item" data-id="TEST-3001">'
        '<div class="area">Lichtenberg</div><h2 class="imageTitle">WBS 100-220 - Neubau 2 Zimmer</h2>'
        '<div class="address">Testallee 3, 10365 Berlin</div>'
        '<ul class="check-property-list"><li>WBS</li></ul>'
        '<a class="immo-button-cta" href="/wohnungen-berlin/angebote/details/test-3001/">Ansehen</a>'
        "</div></div>",
        encoding="utf-8",
    )
    return page


def test_full_alert_flow_with_temp_db_and_outbox(env, tmp_path, capsys):
    db, outbox = env

    # 1. 인증 완료된 가상 구독자 4명
    create_confirmed_subscribers(db)
    assert len(db_rows(db, "SELECT id FROM subscribers WHERE status = 'active'")) == 4

    # 2. WBM 첫 가져오기 = 기준 수집
    assert import_wbm.main(["--no-notify", str(FIXTURES / "list_basic.html")]) == import_wbm.EXIT_ITEM_ERRORS
    assert queue(db) == {}  # 가져오기 단계에서는 대기열이 만들어지지 않는다

    # 9. 기준 수집 매물에는 알림이 생성되지 않는다
    assert notify.main() == notify.EXIT_OK
    assert queue(db) == {} and outbox_files(outbox) == []

    # 3. 기준 이후 새 WBS 매물 (TEST-2001: Hohenschönhausen → Lichtenberg, WBS 140)
    assert import_wbm.main(["--no-notify", str(FIXTURES / "list_second.html")]) == import_wbm.EXIT_OK
    new = db_rows(db, "SELECT district, wbs_categories FROM listings WHERE external_id = 'TEST-2001'")[0]
    assert (new["district"], new["wbs_categories"]) == ("Lichtenberg", "140")  # 4. 지역·등급
    assert queue(db) == {}

    # 5·6. notify 실행: 대기열 생성 → console 발송 → outbox 기록
    capsys.readouterr()
    assert notify.main() == notify.EXIT_OK
    assert queue(db) == {("match@example.org", "TEST-2001"): "console"}  # 8. 나머지 3명은 제외
    files = outbox_files(outbox)
    assert len(files) == 1
    mail = files[0].read_text(encoding="utf-8")
    assert "To: match@example.org" in mail
    assert "새 WBS 매물 1건" in mail and "WBS 140 - 2,5 Zimmer nahe Park" in mail
    assert "https://www.wbm.de/wohnungen-berlin/angebote/details/" in mail
    assert "실제 신청 자격을 보장하지 않습니다" in mail
    unsubscribe = re.search(r"구독 해지: (\S+)", mail).group(1)
    assert unsubscribe.startswith(f"{BASE_URL}/unsubscribe?")
    assert "List-Unsubscribe: <" + unsubscribe + ">" in mail
    printed = capsys.readouterr().out
    assert "match@example.org" not in printed and "m***@example.org" in printed  # 표준 출력은 가림
    assert "t=[redacted]" in printed

    # 7. 같은 파일 다시 가져오기 + notify 다시 실행 → 중복 없음
    assert import_wbm.main(["--no-notify", str(FIXTURES / "list_second.html")]) == import_wbm.EXIT_OK
    assert notify.main() == notify.EXIT_OK
    assert notify.main() == notify.EXIT_OK
    assert len(outbox_files(outbox)) == 1
    assert len(queue(db)) == 1

    # 범위 표기 신규 매물: 특정 등급(140, 180) 구독자에게는 가지 않고 '등급 미표기' 구독자에게만
    assert import_wbm.main(["--no-notify", str(write_range_page(tmp_path))]) == import_wbm.EXIT_OK
    assert notify.main() == notify.EXIT_OK
    assert {k: v for k, v in queue(db).items() if k[1] == "TEST-3001"} == {
        ("unknown-grade@example.org", "TEST-3001"): "console"
    }
    assert len(outbox_files(outbox)) == 2

    # 실제 발송 기록은 없다
    assert db_rows(db, "SELECT COUNT(*) AS n FROM notifications WHERE status = 'sent'")[0]["n"] == 0


def test_import_without_no_notify_runs_the_same_flow(env):
    db, outbox = env
    create_confirmed_subscribers(db)

    assert import_wbm.main([str(FIXTURES / "list_basic.html")]) == import_wbm.EXIT_ITEM_ERRORS
    assert outbox_files(outbox) == []
    assert import_wbm.main([str(FIXTURES / "list_second.html")]) == import_wbm.EXIT_OK

    assert queue(db) == {("match@example.org", "TEST-2001"): "console"}
    assert len(outbox_files(outbox)) == 1
