"""이메일 발송.

로그 정책
- console 모드(기본값)는 실제로 보내지 않는다. 표준 출력에는 받는 주소와 인증·해지 토큰을
  가린 요약만 남긴다. 표준 출력은 운영 로그(cron, systemd 등)로 흘러갈 수 있기 때문이다.
- 개발 중 링크를 직접 열어 봐야 하면 MAIL_CONSOLE_OUTBOX 폴더를 지정한다. 전체 메일은 그 폴더의
  파일에만 저장된다. 운영 서버에서는 지정하지 않는다.
- smtp 모드는 메일 내용을 어디에도 기록하지 않는다.
"""

import re
import smtplib
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TOKEN_PARAM = re.compile(r"([?&](?:token|t)=)[^&\s>]+")


def mask_email(address):
    match = _EMAIL.fullmatch(address or "")
    return f"{match.group(1)}***@{match.group(2)}" if match else "***"


def redact(text):
    """URL 의 인증·해지 토큰과 이메일 주소를 가린다."""
    text = _TOKEN_PARAM.sub(r"\1[redacted]", text)
    return _EMAIL.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)


class ConsoleMailer:
    # 실제로 전달하지 않는다. 발송 기록은 'sent' 가 아니라 'console' 로 남겨야 한다.
    delivers = False

    def __init__(self, sender, stream=None, outbox=None):
        self.sender = sender
        self.stream = stream
        self.outbox = Path(outbox) if outbox else None

    def send(self, to, subject, body, headers=None):
        headers = headers or {}
        saved = None
        if self.outbox:
            self.outbox.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            saved = self.outbox / f"{stamp}.txt"
            extra = "".join(f"{name}: {value}\n" for name, value in headers.items())
            saved.write_text(
                f"From: {self.sender}\nTo: {to}\nSubject: {subject}\n{extra}\n{body}\n", encoding="utf-8"
            )

        extra = "".join(f"{name}: {redact(value)}\n" for name, value in headers.items())
        location = f"\n(전체 내용: {saved})" if saved else ""
        print(
            f"----- [console mail, 실제 발송 안 함] -----\nTo: {mask_email(to)}\nSubject: {subject}\n{extra}\n"
            f"{redact(body)}{location}\n--------------------------",
            file=self.stream or sys.stdout,
            flush=True,
        )


class SmtpMailer:
    delivers = True

    def __init__(self, config):
        self.config = config

    def send(self, to, subject, body, headers=None):
        message = EmailMessage()
        message["From"] = self.config.mail_from
        message["To"] = to
        message["Subject"] = subject
        for name, value in (headers or {}).items():
            message[name] = value
        message.set_content(body)

        config = self.config
        if config.smtp_port == 465:
            client = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=30)
        else:
            client = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=30)
        try:
            if config.smtp_use_tls and config.smtp_port != 465:
                client.starttls()
            if config.smtp_user:
                client.login(config.smtp_user, config.smtp_password)
            client.send_message(message)
        except BaseException:
            client.close()
            raise
        # 여기까지 오면 서버가 메시지를 받았다. 연결 종료(QUIT) 오류로 실패 처리하면
        # 재시도에서 같은 메일이 다시 나가므로 무시한다.
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            pass
        finally:
            client.close()


def create_mailer(config):
    if config.mail_mode == "smtp":
        return SmtpMailer(config)
    return ConsoleMailer(config.mail_from, outbox=config.mail_console_outbox)
