import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

import storage
import subscriptions
from config import load_config

NOW = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
CONFIG = load_config({"BASE_URL": "https://alerts.example.org", "SECRET_KEY": "test-secret"})


class FakeMailer:
    def __init__(self, delivers=True):
        self.delivers = delivers
        self.sent = []
        self.headers = []
        self.fail = False

    def send(self, to, subject, body, headers=None):
        if self.fail:
            raise OSError("SMTP down")
        self.sent.append((to, subject, body))
        self.headers.append(headers or {})

    def last_link(self, path):
        body = self.sent[-1][2]
        return re.search(rf"https://alerts\.example\.org{path}\?\S+", body).group(0)


def query(url, name):
    return parse_qs(urlparse(url).query)[name][0]


@pytest.fixture
def conn():
    connection = storage.connect(":memory:")
    storage.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def mailer():
    return FakeMailer()


def subscribe(conn, mailer, email="Person@Example.org", districts=("Spandau",), categories=("140",), now=NOW):
    subscriptions.request_subscription(conn, mailer, CONFIG, email, districts, categories, now=now)


def confirm_token(mailer):
    return query(mailer.last_link("/confirm"), "token")


def test_request_creates_pending_subscriber_and_sends_mail(conn, mailer):
    subscribe(conn, mailer)

    row = storage.get_subscriber_by_email(conn, "person@example.org")
    assert row["status"] == "pending"
    assert (row["districts"], row["wbs_categories"]) == ("Spandau", "140")
    assert len(mailer.sent) == 1
    assert mailer.sent[0][0] == "person@example.org"


def test_raw_token_is_not_stored(conn, mailer):
    subscribe(conn, mailer)
    token = confirm_token(mailer)

    row = storage.get_subscriber_by_email(conn, "person@example.org")
    assert row["confirm_token_hash"] == subscriptions.hash_token(token)
    dump = "\n".join(conn.iterdump())
    assert token not in dump


def test_token_expires_after_configured_hours(conn, mailer):
    subscribe(conn, mailer)

    row = storage.get_subscriber_by_email(conn, "person@example.org")
    expires = datetime.fromisoformat(row["confirm_expires_at"])
    assert expires == NOW + timedelta(hours=CONFIG.confirm_token_ttl_hours)


def test_confirm_activates_subscription(conn, mailer):
    subscribe(conn, mailer)

    row = subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW + timedelta(hours=1))

    assert row["status"] == "active"
    assert row["confirmed_at"] == "2026-10-20T11:00:00+00:00"
    assert row["confirm_token_hash"] is None


def test_confirm_link_cannot_be_reused(conn, mailer):
    subscribe(conn, mailer)
    token = confirm_token(mailer)
    subscriptions.confirm_subscription(conn, token, now=NOW)

    assert subscriptions.confirm_subscription(conn, token, now=NOW) is None
    assert subscriptions.find_pending_by_token(conn, token, now=NOW) is None


def test_expired_token_is_rejected(conn, mailer):
    subscribe(conn, mailer)
    token = confirm_token(mailer)
    expired = NOW + timedelta(hours=CONFIG.confirm_token_ttl_hours)

    assert subscriptions.confirm_subscription(conn, token, now=expired) is None
    assert storage.get_subscriber_by_email(conn, "person@example.org")["status"] == "pending"


@pytest.mark.parametrize("token", ["", "wrong", "x" * 43])
def test_invalid_token_is_rejected(conn, mailer, token):
    subscribe(conn, mailer)

    assert subscriptions.confirm_subscription(conn, token, now=NOW) is None


@pytest.mark.parametrize("email", ["", "no-at-sign", "a@b", "a b@example.org", "x" * 250 + "@example.org"])
def test_invalid_email_is_rejected(conn, mailer, email):
    with pytest.raises(subscriptions.InvalidSubscription):
        subscribe(conn, mailer, email=email)

    assert mailer.sent == []


def test_unknown_preferences_are_dropped(conn, mailer):
    subscribe(conn, mailer, districts=("Atlantis", "Mitte", "unknown"), categories=("999", "unknown", "100"))

    row = storage.get_subscriber_by_email(conn, "person@example.org")
    assert (row["districts"], row["wbs_categories"]) == ("Mitte,unknown", "100,unknown")


def test_cooldown_rerequest_keeps_conditions_shown_in_confirmation_mail(conn, mailer):
    """[리뷰 1] 새 메일을 보내지 않는 재신청이 인증 메일과 다른 조건을 활성화하면 안 된다."""
    subscribe(conn, mailer, districts=("Spandau",), categories=("140",))
    first_token = confirm_token(mailer)
    first_body = mailer.sent[0][2]

    subscribe(conn, mailer, districts=("Mitte",), categories=("220",), now=NOW + timedelta(minutes=1))

    assert len(mailer.sent) == 1
    row = subscriptions.confirm_subscription(conn, first_token, now=NOW + timedelta(minutes=2))
    assert (row["districts"], row["wbs_categories"]) == ("Spandau", "140")
    assert "지역: Spandau" in first_body and "WBS 등급: WBS 140" in first_body


def test_rerequest_after_cooldown_mail_and_activation_use_new_conditions(conn, mailer):
    subscribe(conn, mailer, districts=("Spandau",), categories=("140",))
    later = NOW + subscriptions.RESEND_COOLDOWN

    subscribe(conn, mailer, districts=("Mitte",), categories=("220",), now=later)

    assert "지역: Mitte" in mailer.sent[-1][2] and "WBS 등급: WBS 220" in mailer.sent[-1][2]
    row = subscriptions.confirm_subscription(conn, confirm_token(mailer), now=later)
    assert (row["districts"], row["wbs_categories"]) == ("Mitte", "220")


def test_duplicate_pending_request_after_cooldown_replaces_token(conn, mailer):
    subscribe(conn, mailer)
    first_token = confirm_token(mailer)

    later = NOW + subscriptions.RESEND_COOLDOWN
    subscribe(conn, mailer, now=later)

    assert len(mailer.sent) == 2
    assert subscriptions.confirm_subscription(conn, first_token, now=later) is None
    assert subscriptions.confirm_subscription(conn, confirm_token(mailer), now=later) is not None
    assert conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0] == 1


def test_request_for_active_subscriber_keeps_preferences(conn, mailer):
    subscribe(conn, mailer)
    subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW)

    later = NOW + subscriptions.RESEND_COOLDOWN
    subscribe(conn, mailer, districts=("Mitte",), now=later)

    row = storage.get_subscriber_by_email(conn, "person@example.org")
    assert (row["status"], row["districts"]) == ("active", "Spandau")
    assert "이미 알림을 받고" in mailer.sent[-1][1]
    assert "/unsubscribe?" in mailer.sent[-1][2]


def test_request_for_active_subscriber_within_cooldown_sends_nothing(conn, mailer):
    subscribe(conn, mailer)
    subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW)

    subscribe(conn, mailer, now=NOW + timedelta(minutes=1))

    assert len(mailer.sent) == 1


def test_mail_failure_rolls_back_new_subscriber(conn, mailer):
    mailer.fail = True

    with pytest.raises(OSError):
        subscribe(conn, mailer)

    assert storage.get_subscriber_by_email(conn, "person@example.org") is None


def test_unsubscribe_deletes_subscriber(conn, mailer):
    subscribe(conn, mailer)
    row = subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW)
    url = subscriptions.unsubscribe_url(CONFIG, row)

    assert subscriptions.unsubscribe(conn, CONFIG, query(url, "s"), query(url, "t")) is True
    assert storage.get_subscriber(conn, row["id"]) is None
    assert subscriptions.unsubscribe(conn, CONFIG, query(url, "s"), query(url, "t")) is False


@pytest.mark.parametrize(
    "subscriber_id, token",
    [("1", "wrong"), ("1", ""), ("abc", "x"), ("999", "x"), (None, None)],
)
def test_unsubscribe_rejects_bad_links(conn, mailer, subscriber_id, token):
    subscribe(conn, mailer)

    assert subscriptions.unsubscribe(conn, CONFIG, subscriber_id, token) is False
    assert storage.get_subscriber_by_email(conn, "person@example.org") is not None


def test_unsubscribe_token_depends_on_secret_key(conn, mailer):
    subscribe(conn, mailer)
    row = storage.get_subscriber_by_email(conn, "person@example.org")
    other = load_config({"SECRET_KEY": "another-secret"})
    url = subscriptions.unsubscribe_url(other, row)

    assert subscriptions.unsubscribe(conn, CONFIG, query(url, "s"), query(url, "t")) is False


def test_resubscribe_after_unsubscribe_requires_new_confirmation(conn, mailer):
    subscribe(conn, mailer)
    row = subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW)
    url = subscriptions.unsubscribe_url(CONFIG, row)
    subscriptions.unsubscribe(conn, CONFIG, query(url, "s"), query(url, "t"))

    subscribe(conn, mailer, now=NOW + timedelta(minutes=1))

    assert storage.get_subscriber_by_email(conn, "person@example.org")["status"] == "pending"
    # 이전 해지 링크는 새 구독에 쓸 수 없다
    assert subscriptions.unsubscribe(conn, CONFIG, query(url, "s"), query(url, "t")) is False


def test_purge_removes_only_old_unconfirmed(conn, mailer):
    subscribe(conn, mailer, email="old@example.org", now=NOW - timedelta(days=8))
    subscribe(conn, mailer, email="recent@example.org", now=NOW - timedelta(days=1))
    subscribe(conn, mailer, email="active@example.org", now=NOW - timedelta(days=30))
    subscriptions.confirm_subscription(conn, confirm_token(mailer), now=NOW - timedelta(days=30))

    deleted = subscriptions.purge_unconfirmed(conn, retention_days=7, now=NOW)

    assert deleted == 1
    emails = {row["email"] for row in conn.execute("SELECT email FROM subscribers")}
    assert emails == {"recent@example.org", "active@example.org"}


def test_purge_counts_from_last_confirmation_mail(conn, mailer):
    subscribe(conn, mailer, now=NOW - timedelta(days=10))
    subscribe(conn, mailer, now=NOW - timedelta(days=1))

    assert subscriptions.purge_unconfirmed(conn, retention_days=7, now=NOW) == 0
