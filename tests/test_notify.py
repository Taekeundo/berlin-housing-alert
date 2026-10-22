import re
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

import storage
import subscriptions
from collectors.base import CollectionResult, Listing
from config import load_config
from jobs.collect import run_collection
from jobs.notify import run_notifications

from tests.test_subscriptions import FakeMailer

CONFIG = load_config(
    {"BASE_URL": "https://alerts.example.org", "SECRET_KEY": "test-secret", "MAIL_MAX_ATTEMPTS": "3"}
)
T0 = datetime(2026, 10, 20, 8, 0, tzinfo=timezone.utc)


def at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def listing(external_id, district="Spandau", categories=("140",), is_wbs=True, source="feed"):
    return Listing(
        source=source,
        external_id=external_id,
        url=f"https://landlord.test/{external_id}",
        title=f"Wohnung {external_id}",
        is_wbs=is_wbs,
        wbs_categories=categories,
        district_raw=district,
        rent_warm=700.0,
        size_m2=60.0,
        rooms=2,
    )


class Feed:
    def __init__(self, name="feed"):
        self.name = name
        self.listings = []
        self.during = None  # 수집 도중에 일어나는 일 (예: 사용자의 구독 인증)

    def collect(self):
        if self.during:
            self.during()
        return CollectionResult(listings=list(self.listings), complete=True)


@pytest.fixture
def conn():
    connection = storage.connect(":memory:")
    storage.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def feed():
    return Feed()


@pytest.fixture
def mailer():
    return FakeMailer()


def collect(conn, feed, minutes, *listings):
    feed.listings = list(listings)
    return run_collection(conn, feed, close_after_missed_runs=2, now=at(minutes))


def add_subscriber(conn, email, minutes, districts=(), categories=(), confirm=True):
    signup = FakeMailer()
    now = T0 + timedelta(minutes=minutes)
    subscriptions.request_subscription(conn, signup, CONFIG, email, districts, categories, now=now)
    if confirm:
        token = parse_qs(urlparse(signup.last_link("/confirm")).query)["token"][0]
        subscriptions.confirm_subscription(conn, token, now=now)
    return storage.get_subscriber_by_email(conn, email)


def notify(conn, mailer, minutes):
    return run_notifications(conn, mailer, CONFIG, now=at(minutes))


def mailed_ids(mailer, index=-1):
    return re.findall(r"Wohnung (\w+)", mailer.sent[index][2])


def statuses(conn):
    return {
        row["external_id"]: row["status"]
        for row in conn.execute(
            "SELECT l.external_id, n.status FROM notifications n JOIN listings l ON l.id = n.listing_id"
        )
    }


def baseline_with_subscriber(conn, feed, **subscriber):
    """기존 매물 A 로 기준 수집을 하고, 이후 구독자를 인증시킨다."""
    collect(conn, feed, 0, listing("A"))
    return add_subscriber(conn, "person@example.org", 10, **subscriber)


def test_first_collection_is_baseline_and_not_notified(conn, feed, mailer):
    add_subscriber(conn, "early@example.org", 0)
    collect(conn, feed, 10, listing("A"), listing("B"))

    summary = notify(conn, mailer, 20)

    assert summary.queued == 0
    assert mailer.sent == []


def test_new_listing_after_baseline_is_notified(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))

    summary = notify(conn, mailer, 30)

    assert (summary.queued, summary.emails, summary.delivered) == (1, 1, 1)
    assert mailer.sent[0][0] == "person@example.org"
    assert mailed_ids(mailer) == ["B"]
    assert statuses(conn) == {"B": "sent"}


def test_listing_seen_before_confirmation_is_not_notified(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    collect(conn, feed, 10, listing("A"), listing("B"))
    add_subscriber(conn, "person@example.org", 20)

    notify(conn, mailer, 30)

    assert mailer.sent == []


def test_new_source_first_run_is_baseline_too(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    other = Feed("other")
    collect(conn, other, 20, listing("X", source="other"))

    notify(conn, mailer, 30)

    assert mailer.sent == []


def test_unconfirmed_subscriber_gets_nothing(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    add_subscriber(conn, "pending@example.org", 10, confirm=False)
    collect(conn, feed, 20, listing("A"), listing("B"))

    notify(conn, mailer, 30)

    assert mailer.sent == []


def test_district_and_category_matching(conn, feed, mailer):
    baseline_with_subscriber(conn, feed, districts=("Spandau", "Mitte"), categories=("140", "160"))
    collect(
        conn,
        feed,
        20,
        listing("A"),
        listing("B1", district="Staaken", categories=("140",)),
        listing("B2", district="Mitte", categories=("100", "160")),
        listing("C1", district="Neukölln", categories=("140",)),
        listing("C2", district="Spandau", categories=("180",)),
        listing("C3", district="Spandau", categories=()),
        listing("C4", district="Spandau", categories=(), is_wbs=False),
    )

    notify(conn, mailer, 30)

    assert sorted(mailed_ids(mailer)) == ["B1", "B2"]


def test_unknown_category_only_when_requested(conn, feed, mailer):
    baseline_with_subscriber(conn, feed, categories=("unknown",))
    collect(conn, feed, 20, listing("A"), listing("U", categories=()), listing("K", categories=("140",)))

    notify(conn, mailer, 30)

    assert mailed_ids(mailer) == ["U"]


def test_empty_preferences_match_all_wbs_listings_but_not_regular(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(
        conn,
        feed,
        20,
        listing("A"),
        listing("U", categories=(), district="Nirgendwo"),
        listing("K", categories=("220",)),
        listing("R", categories=(), is_wbs=False),
    )

    notify(conn, mailer, 30)

    assert sorted(mailed_ids(mailer)) == ["K", "U"]


def test_listings_are_grouped_into_one_email_per_subscriber(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    add_subscriber(conn, "second@example.org", 10, districts=("Mitte",))
    collect(conn, feed, 20, listing("A"), listing("B"), listing("C"), listing("M", district="Mitte"))

    summary = notify(conn, mailer, 30)

    assert summary.emails == 2
    by_recipient = {to: re.findall(r"Wohnung (\w+)", body) for to, _, body in mailer.sent}
    assert by_recipient == {"person@example.org": ["B", "C", "M"], "second@example.org": ["M"]}


def test_no_duplicate_on_repeated_runs(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    notify(conn, mailer, 30)

    collect(conn, feed, 40, listing("A"), listing("B"))
    summary = notify(conn, mailer, 50)

    assert (summary.queued, summary.emails) == (0, 0)
    assert len(mailer.sent) == 1


def test_unique_constraint_blocks_duplicate_rows(conn, feed, mailer):
    subscriber = baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    notify(conn, mailer, 30)
    listing_id = storage.get_listing_by_external_id(conn, "feed", "B")["id"]

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO notifications (subscriber_id, listing_id, status, created_at, updated_at) "
            "VALUES (?, ?, 'pending', 'x', 'x')",
            (subscriber["id"], listing_id),
        )


def test_failure_is_retried_on_next_run(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    mailer.fail = True

    first = notify(conn, mailer, 30)

    assert (first.failed, first.emails) == (1, 0)
    row = conn.execute("SELECT * FROM notifications").fetchone()
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert "SMTP down" in row["last_error"]

    mailer.fail = False
    second = notify(conn, mailer, 40)

    assert (second.emails, second.delivered) == (1, 1)
    row = conn.execute("SELECT * FROM notifications").fetchone()
    assert (row["status"], row["attempts"], row["last_error"]) == ("sent", 2, None)


def test_gives_up_after_max_attempts(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    mailer.fail = True

    for minute in (30, 40, 50):
        notify(conn, mailer, minute)
    row = conn.execute("SELECT * FROM notifications").fetchone()
    assert (row["status"], row["attempts"]) == ("gave_up", CONFIG.mail_max_attempts)

    mailer.fail = False
    summary = notify(conn, mailer, 60)

    assert summary.emails == 0
    assert mailer.sent == []


def test_interrupted_send_becomes_unknown_and_is_not_resent(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))

    class Crash(BaseException):
        """프로세스 중단을 흉내 낸다 (일반 Exception 처리에 잡히지 않음)."""

    class CrashingMailer(FakeMailer):
        def send(self, *args, **kwargs):
            raise Crash()

    with pytest.raises(Crash):
        notify(conn, CrashingMailer(), 30)
    assert statuses(conn) == {"B": "sending"}

    summary = notify(conn, mailer, 40)

    assert summary.recovered_unknown == 1
    assert statuses(conn) == {"B": "unknown"}
    assert mailer.sent == []


def test_console_mode_is_recorded_separately_from_real_delivery(conn, feed):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    console = FakeMailer(delivers=False)

    summary = notify(conn, console, 30)

    assert (summary.console, summary.delivered) == (1, 0)
    assert statuses(conn) == {"B": "console"}
    assert storage.notification_counts(conn).get("sent") is None


def test_every_email_contains_working_unsubscribe_link(conn, feed, mailer):
    subscriber = baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    notify(conn, mailer, 30)

    link = mailer.last_link("/unsubscribe")
    assert mailer.headers[-1]["List-Unsubscribe"] == f"<{link}>"
    params = parse_qs(urlparse(link).query)
    assert subscriptions.unsubscribe(conn, CONFIG, params["s"][0], params["t"][0])
    assert storage.get_subscriber(conn, subscriber["id"]) is None


def test_unsubscribed_user_gets_no_more_mail(conn, feed, mailer):
    subscriber = baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    mailer.fail = True
    notify(conn, mailer, 30)  # 실패해서 재시도 대기 중

    url = subscriptions.unsubscribe_url(CONFIG, subscriber)
    params = parse_qs(urlparse(url).query)
    subscriptions.unsubscribe(conn, CONFIG, params["s"][0], params["t"][0])
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0

    mailer.fail = False
    collect(conn, feed, 40, listing("A"), listing("B"), listing("C"))
    summary = notify(conn, mailer, 50)

    assert (summary.queued, summary.emails) == (0, 0)
    assert mailer.sent == []


def test_listing_closed_before_retry_is_skipped(conn, feed, mailer):
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    mailer.fail = True
    notify(conn, mailer, 30)
    collect(conn, feed, 40, listing("A"))
    collect(conn, feed, 50, listing("A"))  # B 마감

    mailer.fail = False
    summary = notify(conn, mailer, 60)

    assert (summary.skipped, summary.emails) == (1, 0)
    assert statuses(conn) == {"B": "skipped"}


def test_email_content(conn, feed, mailer):
    baseline_with_subscriber(conn, feed, districts=("Spandau",))
    collect(
        conn,
        feed,
        20,
        listing("A"),
        listing("B", district="Staaken", categories=("160", "180")),
        listing("U", categories=()),
    )

    notify(conn, mailer, 30)

    subject, body = mailer.sent[0][1:]
    assert subject == "[Berlin Housing Alert] 새 WBS 매물 2건"
    assert "Spandau (Staaken)" in body
    assert "WBS: 160, 180" in body
    assert "등급 미표기" in body
    assert "700 €" in body and "60 m²" in body
    assert "https://landlord.test/B" in body
    assert "지역: Spandau" in body


def test_synthetic_listing_is_labelled_in_email(conn, mailer):
    synthetic = Feed("synthetic")
    collect(conn, synthetic, 0, listing("A", source="synthetic"))
    add_subscriber(conn, "person@example.org", 10)
    collect(conn, synthetic, 20, listing("A", source="synthetic"), listing("B", source="synthetic"))

    notify(conn, mailer, 30)

    body = mailer.sent[0][2]
    assert "[테스트 매물]" in body
    assert "없음 (개발용 합성 매물)" in body
    assert "landlord.test" not in body


# --- 리뷰 5: 신규 매물과 구독 인증 시각이 같은 초인 경우 ---------------------------


def test_listing_first_seen_in_same_second_as_confirmation_is_notified(conn, feed, mailer):
    """기준: first_seen >= confirmed_at (같은 초 포함). 놓치는 쪽보다 보내는 쪽을 택한다."""
    collect(conn, feed, 0, listing("A"))
    add_subscriber(conn, "person@example.org", 20)  # 인증 시각 = at(20)
    collect(conn, feed, 20, listing("A"), listing("B"))  # first_seen = at(20)

    notify(conn, mailer, 30)

    assert mailed_ids(mailer) == ["B"]


def test_listing_first_seen_one_second_before_confirmation_is_not_notified(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    feed.listings = [listing("A"), listing("B")]
    run_collection(conn, feed, 2, now=(T0 + timedelta(minutes=20, seconds=-1)).isoformat(timespec="seconds"))
    add_subscriber(conn, "person@example.org", 20)

    notify(conn, mailer, 30)

    assert mailer.sent == []


def test_stored_timestamps_share_one_comparable_format():
    """시각은 문자열로 비교하므로 모든 작업이 같은 UTC 형식(초 단위, +00:00)을 써야 한다."""
    from jobs import collect as collect_job, notify as notify_job

    pattern = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
    values = [
        collect_job.utc_now(),
        notify_job.utc_now(),
        subscriptions._iso(subscriptions.utc_now()),
    ]
    assert all(pattern.match(value) for value in values), values


# --- 리뷰 2: 발송 전 오류와 발송 여부 불명 구분 -----------------------------------


def test_render_error_before_sending_is_failed_not_unknown(conn, feed, mailer, monkeypatch):
    import jobs.notify as notify_job

    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    original = notify_job.render_email
    monkeypatch.setattr(notify_job, "render_email", lambda *a: (_ for _ in ()).throw(ValueError("bad template")))

    summary = notify(conn, mailer, 30)

    row = conn.execute("SELECT * FROM notifications").fetchone()
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert row["last_error"].startswith("발송 전 오류")
    assert summary.failed == 1 and mailer.sent == []

    monkeypatch.setattr(notify_job, "render_email", original)
    second = notify(conn, mailer, 40)

    assert second.recovered_unknown == 0
    assert statuses(conn) == {"B": "sent"}


def test_smtp_error_after_message_accepted_is_not_reported_as_failure(monkeypatch):
    """서버가 메시지를 받은 뒤 연결 종료(QUIT)에서 난 오류는 재발송 대상이 아니다."""
    import smtplib

    import mailer as mailer_module

    events = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            events.append("connect")

        def starttls(self):
            events.append("starttls")

        def login(self, user, password):
            events.append("login")

        def send_message(self, message):
            events.append("send")

        def quit(self):
            raise smtplib.SMTPServerDisconnected("connection dropped")

        def close(self):
            events.append("close")

    monkeypatch.setattr(mailer_module.smtplib, "SMTP", FakeSMTP)
    smtp_config = load_config(
        {"MAIL_MODE": "smtp", "SMTP_HOST": "smtp.invalid", "SECRET_KEY": "x" * 32, "SMTP_USER": "u"}
    )

    mailer_module.SmtpMailer(smtp_config).send("person@example.org", "s", "b")

    assert events == ["connect", "starttls", "login", "send", "close"]


# --- 리뷰 3: 종료 코드와 경고 로그 -------------------------------------------------


def test_exit_code_policy():
    from jobs.notify import EXIT_ATTENTION, EXIT_OK, EXIT_RETRY_PENDING, NotifySummary, exit_code

    assert exit_code(NotifySummary(emails=3, delivered=3)) == EXIT_OK
    assert exit_code(NotifySummary(failed=1)) == EXIT_RETRY_PENDING
    assert exit_code(NotifySummary(failed=1, gave_up=1)) == EXIT_ATTENTION
    assert exit_code(NotifySummary(recovered_unknown=1)) == EXIT_ATTENTION
    assert len({EXIT_OK, EXIT_RETRY_PENDING, EXIT_ATTENTION, 1}) == 4  # 1 은 예기치 않은 오류


def test_main_returns_codes_and_logs_without_personal_data(tmp_path, monkeypatch, caplog):
    import logging

    import jobs.notify as notify_job

    db = tmp_path / "app.db"
    conn = storage.connect(db)
    storage.init_db(conn)
    feed = Feed()
    baseline_with_subscriber(conn, feed)
    collect(conn, feed, 20, listing("A"), listing("B"))
    conn.close()

    failing = FakeMailer()
    failing.fail = True
    monkeypatch.setenv("DATABASE_PATH", str(db))
    monkeypatch.setenv("MAIL_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(notify_job, "create_mailer", lambda config: failing)
    caplog.set_level(logging.INFO, logger="jobs.notify")

    assert notify_job.main() == notify_job.EXIT_RETRY_PENDING
    assert any(r.levelno == logging.WARNING for r in caplog.records)

    caplog.clear()
    assert notify_job.main() == notify_job.EXIT_ATTENTION
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert "person@example.org" not in caplog.text

    caplog.clear()
    failing.fail = False
    assert notify_job.main() == notify_job.EXIT_OK


def test_one_failing_recipient_does_not_stop_others(conn, feed):
    class PickyMailer(FakeMailer):
        def send(self, to, subject, body, headers=None):
            if to == "person@example.org":
                raise OSError("temporary failure")
            super().send(to, subject, body, headers)

    baseline_with_subscriber(conn, feed)
    add_subscriber(conn, "second@example.org", 10)
    collect(conn, feed, 20, listing("A"), listing("B"))
    mailer = PickyMailer()

    summary = notify(conn, mailer, 30)

    assert (summary.failed, summary.emails) == (1, 1)
    assert [to for to, _, _ in mailer.sent] == ["second@example.org"]


# --- 긴 수집 도중 구독 인증 (first_seen = 수집 성공 후 DB 반영 직전 시각) -------------


def clock_at(*minutes):
    """호출될 때마다 다음 시각을 돌려주는 시계 (수집 시작, DB 반영 직전 순)."""
    values = iter(at(m) for m in minutes)
    return lambda: next(values)


def test_listing_found_in_collection_during_which_user_confirmed_is_notified(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    signup = FakeMailer()
    subscriptions.request_subscription(
        conn, signup, CONFIG, "person@example.org", (), (), now=T0 + timedelta(minutes=5)
    )
    token = parse_qs(urlparse(signup.last_link("/confirm")).query)["token"][0]

    # 10분에 수집 시작 → 11분에 인증 완료 → 13분에 수집 종료·DB 반영
    feed.listings = [listing("A"), listing("B")]
    feed.during = lambda: subscriptions.confirm_subscription(conn, token, now=T0 + timedelta(minutes=11))
    run_collection(conn, feed, 2, clock=clock_at(10, 13))

    notify(conn, mailer, 14)

    assert mailed_ids(mailer) == ["B"]


def test_user_confirmed_after_collection_completed_gets_no_alert_for_existing_listings(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    feed.listings = [listing("A"), listing("B")]
    run_collection(conn, feed, 2, clock=clock_at(10, 13))  # B 는 13분부터 DB·목록 화면에 보임
    add_subscriber(conn, "person@example.org", 14)

    notify(conn, mailer, 15)
    run_collection(conn, feed, 2, clock=clock_at(20, 21))
    notify(conn, mailer, 22)

    assert mailer.sent == []



# --- WBS 범위 표기 매물의 알림 매칭 ---------------------------------------------------


def test_range_listing_is_not_matched_to_specific_grades(conn, feed, mailer):
    collect(conn, feed, 0, listing("A"))
    add_subscriber(conn, "grade@example.org", 10, categories=("140",))
    add_subscriber(conn, "unknown@example.org", 10, categories=("unknown",))
    add_subscriber(conn, "all@example.org", 10)
    from collectors.wbs import extract_wbs_categories

    ranged = listing("R", categories=extract_wbs_categories("WBS 100-220 - Neubau"))
    collect(conn, feed, 20, listing("A"), ranged)

    notify(conn, mailer, 30)

    recipients = sorted(to for to, _, _ in mailer.sent)
    assert recipients == ["all@example.org", "unknown@example.org"]
    body = next(body for to, _, body in mailer.sent if to == "unknown@example.org")
    assert "등급 미표기" in body
    assert "실제 신청 자격을 보장하지 않습니다" in body
