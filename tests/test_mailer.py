import io
import logging

from mailer import ConsoleMailer, mask_email, redact

BODY = (
    "확인: https://alerts.example.org/confirm?token=SECRET-CONFIRM-TOKEN\n"
    "해지: https://alerts.example.org/unsubscribe?s=12&t=SECRET-UNSUB-TOKEN\n"
)


def test_mask_email():
    assert mask_email("person@example.org") == "p***@example.org"
    assert mask_email("x@example.org") == "x***@example.org"
    assert mask_email("not-an-email") == "***"


def test_redact_removes_tokens_and_addresses():
    text = redact(BODY + "To person@example.org")

    assert "SECRET-CONFIRM-TOKEN" not in text and "SECRET-UNSUB-TOKEN" not in text
    assert "token=[redacted]" in text and "t=[redacted]" in text
    assert "person@example.org" not in text and "p***@example.org" in text


def test_console_mailer_output_is_redacted_by_default():
    """[리뷰 6] 기본 console 출력(운영 로그로 흘러갈 수 있음)에 주소와 토큰이 남지 않아야 한다."""
    stream = io.StringIO()

    ConsoleMailer("alerts@example.com", stream=stream).send(
        "person@example.org", "제목", BODY, headers={"List-Unsubscribe": "<https://x/unsubscribe?s=1&t=SECRET-H>"}
    )

    out = stream.getvalue()
    assert "person@example.org" not in out
    assert "SECRET" not in out
    assert "p***@example.org" in out and "제목" in out


def test_console_mailer_writes_full_message_only_to_dev_outbox(tmp_path):
    stream = io.StringIO()
    outbox = tmp_path / "outbox"

    ConsoleMailer("alerts@example.com", stream=stream, outbox=outbox).send("person@example.org", "제목", BODY)

    files = list(outbox.iterdir())
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8")
    assert "person@example.org" in content and "SECRET-CONFIRM-TOKEN" in content
    assert "SECRET" not in stream.getvalue()
    assert str(files[0].name) in stream.getvalue()


def test_web_mail_failure_log_has_no_address(tmp_path, caplog):
    from dataclasses import replace

    from config import load_config
    from web.app import create_app

    class RefusingMailer:
        delivers = True

        def send(self, to, subject, body, headers=None):
            raise OSError(f"recipient refused: {to}")

    config = replace(load_config({}), database_path=tmp_path / "app.db")
    client = create_app(config, mailer=RefusingMailer()).test_client()
    caplog.set_level(logging.ERROR)

    response = client.post("/subscribe", data={"email": "person@example.org"})

    assert response.status_code == 503
    assert caplog.records
    assert "person@example.org" not in caplog.text


# --- SMTP: 서버가 DATA 를 수락(250)한 경우에만 성공 ---------------------------------

import smtplib

import pytest

import mailer as mailer_module
from config import load_config


def fake_smtp(events, send_error=None):
    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            events.append("connect")

        def starttls(self):
            events.append("starttls")

        def send_message(self, message):
            events.append("send")
            if send_error:
                raise send_error

        def quit(self):
            events.append("quit")

        def close(self):
            events.append("close")

    return FakeSMTP


SMTP_CONFIG = load_config({"MAIL_MODE": "smtp", "SMTP_HOST": "smtp.invalid", "SECRET_KEY": "x" * 32})


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPDataError(554, b"Message rejected"),
        smtplib.SMTPRecipientsRefused({"person@example.org": (550, b"No such user")}),
        smtplib.SMTPSenderRefused(553, b"Sender rejected", "alerts@example.com"),
        smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
    ],
    ids=["data-rejected", "recipient-refused", "sender-refused", "disconnected-during-send"],
)
def test_smtp_errors_before_data_accepted_are_raised(monkeypatch, error):
    events = []
    monkeypatch.setattr(mailer_module.smtplib, "SMTP", fake_smtp(events, error))

    with pytest.raises(type(error)):
        mailer_module.SmtpMailer(SMTP_CONFIG).send("person@example.org", "s", "b")

    assert events == ["connect", "starttls", "send", "close"]  # QUIT 무시 경로로 가지 않음


def test_smtp_success_calls_quit(monkeypatch):
    events = []
    monkeypatch.setattr(mailer_module.smtplib, "SMTP", fake_smtp(events))

    mailer_module.SmtpMailer(SMTP_CONFIG).send("person@example.org", "s", "b")

    assert events == ["connect", "starttls", "send", "quit", "close"]
