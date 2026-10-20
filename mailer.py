"""이메일 발송. 기본값인 console 모드는 실제로 보내지 않고 표준 출력에 내용을 찍는다."""

import smtplib
import sys
from email.message import EmailMessage


class ConsoleMailer:
    def __init__(self, sender, stream=None):
        self.sender = sender
        self.stream = stream

    def send(self, to, subject, body):
        stream = self.stream or sys.stdout
        print(
            f"----- [console mail] -----\nFrom: {self.sender}\nTo: {to}\nSubject: {subject}\n\n"
            f"{body}\n--------------------------",
            file=stream,
            flush=True,
        )


class SmtpMailer:
    def __init__(self, config):
        self.config = config

    def send(self, to, subject, body):
        message = EmailMessage()
        message["From"] = self.config.mail_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

        config = self.config
        if config.smtp_port == 465:
            client = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=30)
        else:
            client = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=30)
        with client:
            if config.smtp_use_tls and config.smtp_port != 465:
                client.starttls()
            if config.smtp_user:
                client.login(config.smtp_user, config.smtp_password)
            client.send_message(message)


def create_mailer(config):
    if config.mail_mode == "smtp":
        return SmtpMailer(config)
    return ConsoleMailer(config.mail_from)
