import re
from dataclasses import replace
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest

import storage
import subscriptions
from config import load_config
from web.app import create_app

from tests.test_subscriptions import FakeMailer


@pytest.fixture
def mailer():
    return FakeMailer()


@pytest.fixture
def app_and_db(tmp_path, mailer):
    config = replace(
        load_config({"BASE_URL": "https://alerts.example.org", "SECRET_KEY": "test-secret"}),
        database_path=tmp_path / "app.db",
    )
    return create_app(config, mailer=mailer), config.database_path


@pytest.fixture
def client(app_and_db):
    return app_and_db[0].test_client()


def db_row(app_and_db, email="person@example.org"):
    conn = storage.connect(app_and_db[1])
    row = storage.get_subscriber_by_email(conn, email)
    conn.close()
    return row


def local(url):
    """메일 속 절대 URL을 테스트 클라이언트용 경로로 바꾼다."""
    parsed = urlparse(url)
    return f"{parsed.path}?{parsed.query}"


def submit(client, email="person@example.org", districts=("Spandau",), categories=("140",)):
    return client.post("/subscribe", data={"email": email, "district": list(districts), "wbs": list(categories)})


def test_subscribe_form_renders_with_prefilled_filters(client):
    html = client.get("/subscribe?district=Mitte&wbs=160&wbs=999").get_data(as_text=True)

    assert re.search(r'value="Mitte"\s+checked', html)
    assert re.search(r'value="160"\s+checked', html)
    assert "999" not in html


def test_full_flow_subscribe_confirm_unsubscribe(client, mailer, app_and_db):
    response = submit(client)
    assert response.status_code == 303
    assert response.headers["Location"].endswith("/subscribe/sent")
    assert db_row(app_and_db)["status"] == "pending"

    confirm_link = local(mailer.last_link("/confirm"))
    page = client.get(confirm_link)
    assert page.status_code == 200
    assert "신청 확인" in page.get_data(as_text=True)
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Referrer-Policy"] == "no-referrer"
    # GET 만으로는 인증되지 않는다 (메일 스캐너 대비)
    assert db_row(app_and_db)["status"] == "pending"

    token = parse_qs(urlparse(confirm_link).query)["token"][0]
    done = client.post("/confirm", data={"token": token})
    assert done.status_code == 200
    assert "완료" in done.get_data(as_text=True)
    row = db_row(app_and_db)
    assert row["status"] == "active"

    unsubscribe_link = local(subscriptions.unsubscribe_url(load_config({"SECRET_KEY": "test-secret"}), row))
    params = parse_qs(urlparse(unsubscribe_link).query)
    assert client.get(unsubscribe_link).status_code == 200
    assert db_row(app_and_db) is not None

    gone = client.post("/unsubscribe", data={"s": params["s"][0], "t": params["t"][0]})
    assert gone.status_code == 200
    assert db_row(app_and_db) is None
    assert client.post("/unsubscribe", data={"s": params["s"][0], "t": params["t"][0]}).status_code == 400


def test_reused_confirm_link_is_rejected(client, mailer):
    submit(client)
    token = parse_qs(urlparse(mailer.last_link("/confirm")).query)["token"][0]
    client.post("/confirm", data={"token": token})

    assert client.post("/confirm", data={"token": token}).status_code == 400
    assert client.get(f"/confirm?token={token}").status_code == 400


def test_expired_confirm_link_is_rejected(client, mailer, app_and_db):
    submit(client)
    token = parse_qs(urlparse(mailer.last_link("/confirm")).query)["token"][0]
    later = subscriptions.utc_now() + timedelta(hours=25)

    with mock.patch("subscriptions.utc_now", return_value=later):
        assert client.get(f"/confirm?token={token}").status_code == 400
        assert client.post("/confirm", data={"token": token}).status_code == 400
    assert db_row(app_and_db)["status"] == "pending"


@pytest.mark.parametrize("path", ["/confirm", "/confirm?token=", "/confirm?token=nope"])
def test_invalid_confirm_link_is_rejected(client, path):
    response = client.get(path)

    assert response.status_code == 400
    assert "유효하지 않습니다" in response.get_data(as_text=True)


def test_invalid_email_shows_error_and_keeps_input(client, mailer):
    response = submit(client, email="not-an-email", districts=("Mitte",))

    html = response.get_data(as_text=True)
    assert response.status_code == 400
    assert "올바른 이메일" in html
    assert 'value="not-an-email"' in html
    assert re.search(r'value="Mitte"\s+checked', html)
    assert mailer.sent == []


def test_duplicate_request_gives_same_response(client, mailer, app_and_db):
    first = submit(client)
    second = submit(client)

    assert first.status_code == second.status_code == 303
    assert len(mailer.sent) == 1
    with storage.connect(app_and_db[1]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0] == 1


def test_mail_failure_shows_error_and_stores_nothing(client, mailer, app_and_db):
    mailer.fail = True

    response = submit(client)

    assert response.status_code == 503
    assert db_row(app_and_db) is None


@pytest.mark.parametrize("query", ["", "?s=1", "?s=1&t=wrong", "?s=abc&t=x"])
def test_invalid_unsubscribe_link_is_rejected(client, query):
    assert client.get(f"/unsubscribe{query}").status_code == 400


def test_listing_page_links_to_subscribe_with_filters(client):
    html = client.get("/?district=Spandau&wbs=140").get_data(as_text=True)

    assert 'href="/subscribe?district=Spandau&amp;wbs=140"' in html


# --- 리뷰 4: 구독 신청 요청 제한 ---------------------------------------------------


def limited_client(tmp_path, mailer, clock, **env):
    values = {"SECRET_KEY": "test-secret", "SUBSCRIBE_RATE_LIMIT": "3", "SUBSCRIBE_RATE_WINDOW_MINUTES": "10"}
    values.update(env)
    config = replace(load_config(values), database_path=tmp_path / "app.db")
    return create_app(config, mailer=mailer, clock=clock).test_client()


def post_from(client, ip, email="person@example.org", forwarded=None):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    return client.post(
        "/subscribe", data={"email": email}, headers=headers, environ_base={"REMOTE_ADDR": ip}
    )


def test_subscribe_requests_are_rate_limited_per_ip(tmp_path, mailer):
    now = [1000.0]
    client = limited_client(tmp_path, mailer, clock=lambda: now[0])

    codes = [post_from(client, "203.0.113.5", f"user{i}@example.org").status_code for i in range(4)]

    assert codes == [303, 303, 303, 429]
    blocked = post_from(client, "203.0.113.5", "user9@example.org")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    assert post_from(client, "198.51.100.7", "other@example.org").status_code == 303

    now[0] += 10 * 60 + 1
    assert post_from(client, "203.0.113.5", "user9@example.org").status_code == 303


def test_forwarded_header_is_ignored_without_trusted_proxy(tmp_path, mailer):
    client = limited_client(tmp_path, mailer, clock=lambda: 1000.0)

    codes = [
        post_from(client, "203.0.113.5", f"user{i}@example.org", forwarded=f"192.0.2.{i}").status_code
        for i in range(4)
    ]

    assert codes[-1] == 429


def test_forwarded_header_is_used_with_one_trusted_proxy(tmp_path, mailer):
    client = limited_client(tmp_path, mailer, clock=lambda: 1000.0, TRUSTED_PROXY_COUNT="1")

    codes = [
        post_from(client, "127.0.0.1", f"user{i}@example.org", forwarded=f"192.0.2.{i}").status_code
        for i in range(4)
    ]
    assert codes == [303, 303, 303, 303]

    same = [post_from(client, "127.0.0.1", f"x{i}@example.org", forwarded="192.0.2.50").status_code for i in range(4)]
    assert same[-1] == 429


def test_rate_limit_does_not_apply_to_pages_or_confirmation(tmp_path, mailer):
    client = limited_client(tmp_path, mailer, clock=lambda: 1000.0, SUBSCRIBE_RATE_LIMIT="1")
    post_from(client, "203.0.113.5")

    assert client.get("/subscribe", environ_base={"REMOTE_ADDR": "203.0.113.5"}).status_code == 200
    assert client.get("/", environ_base={"REMOTE_ADDR": "203.0.113.5"}).status_code == 200
