"""환경변수에서 설정을 읽는다.

.env 파일이 있으면 먼저 읽고, 이미 설정된 환경변수가 우선한다.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent

MAIL_MODES = ("console", "smtp")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    database_path: Path
    secret_key: str
    base_url: str
    mail_mode: str
    mail_from: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_use_tls: bool
    close_after_missed_runs: int
    mail_max_attempts: int


def _bool(value, name):
    value = value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} 값이 올바르지 않습니다: {value!r}")


def _positive_int(value, name):
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{name} 는 정수여야 합니다: {value!r}") from None
    if number < 1:
        raise ConfigError(f"{name} 는 1 이상이어야 합니다: {number}")
    return number


def load_config(environ=None):
    """환경변수로 Config 를 만든다. 테스트에서는 environ 에 dict 를 넘긴다."""
    if environ is None:
        load_dotenv(PROJECT_ROOT / ".env")
        environ = os.environ

    def get(name, default=""):
        return environ.get(name, default).strip()

    database_path = Path(get("DATABASE_PATH", "data/app.db"))
    if not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path

    mail_mode = get("MAIL_MODE", "console").lower()
    if mail_mode not in MAIL_MODES:
        raise ConfigError(f"MAIL_MODE 는 {MAIL_MODES} 중 하나여야 합니다: {mail_mode!r}")

    config = Config(
        database_path=database_path,
        secret_key=get("SECRET_KEY", "dev-secret-key"),
        base_url=get("BASE_URL", "http://localhost:5000").rstrip("/"),
        mail_mode=mail_mode,
        mail_from=get("MAIL_FROM", "alerts@example.com"),
        smtp_host=get("SMTP_HOST"),
        smtp_port=_positive_int(get("SMTP_PORT", "587"), "SMTP_PORT"),
        smtp_user=get("SMTP_USER"),
        smtp_password=get("SMTP_PASSWORD"),
        smtp_use_tls=_bool(get("SMTP_USE_TLS", "true"), "SMTP_USE_TLS"),
        close_after_missed_runs=_positive_int(
            get("CLOSE_AFTER_MISSED_RUNS", "2"), "CLOSE_AFTER_MISSED_RUNS"
        ),
        mail_max_attempts=_positive_int(get("MAIL_MAX_ATTEMPTS", "5"), "MAIL_MAX_ATTEMPTS"),
    )

    if config.mail_mode == "smtp":
        missing = [
            name
            for name, value in (("SMTP_HOST", config.smtp_host), ("MAIL_FROM", config.mail_from))
            if not value
        ]
        if missing:
            raise ConfigError(f"MAIL_MODE=smtp 에는 다음 값이 필요합니다: {', '.join(missing)}")

    return config
