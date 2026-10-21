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

    def collect(self):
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
