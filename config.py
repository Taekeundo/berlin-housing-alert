"""환경변수에서 설정을 읽는다.

.env 파일이 있으면 먼저 읽고, 이미 설정된 환경변수가 우선한다.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent

MAIL_MODES = ("console", "smtp")
DEFAULT_SECRET_KEY = "dev-secret-key"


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
    confirm_token_ttl_hours: int
    unconfirmed_retention_days: int
    subscribe_rate_limit: int
    subscribe_rate_window_minutes: int
    trusted_proxy_count: int
    mail_console_outbox: Path | None


def _bool(value, name):
    value = value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} 값이 올바르지 않습니다: {value!r}")


def _int_at_least(value, name, minimum):
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{name} 는 정수여야 합니다: {value!r}") from None
    if number < minimum:
        raise ConfigError(f"{name} 는 {minimum} 이상이어야 합니다: {number}")
    return number


def _positive_int(value, name):
    return _int_at_least(value, name, 1)


def _project_path(value):
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_config(environ=None):
    """환경변수로 Config 를 만든다. 테스트에서는 environ 에 dict 를 넘긴다."""
    if environ is None:
        load_dotenv(PROJECT_ROOT / ".env")
        environ = os.environ

    def get(name, default=""):
        return environ.get(name, default).strip()

    database_path = _project_path(get("DATABASE_PATH", "data/app.db"))
    outbox = get("MAIL_CONSOLE_OUTBOX")

    mail_mode = get("MAIL_MODE", "console").lower()
    if mail_mode not in MAIL_MODES:
        raise ConfigError(f"MAIL_MODE 는 {MAIL_MODES} 중 하나여야 합니다: {mail_mode!r}")

    config = Config(
        database_path=database_path,
        secret_key=get("SECRET_KEY", DEFAULT_SECRET_KEY),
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
        confirm_token_ttl_hours=_positive_int(
            get("CONFIRM_TOKEN_TTL_HOURS", "24"), "CONFIRM_TOKEN_TTL_HOURS"
        ),
        unconfirmed_retention_days=_positive_int(
            get("UNCONFIRMED_RETENTION_DAYS", "7"), "UNCONFIRMED_RETENTION_DAYS"
        ),
        subscribe_rate_limit=_positive_int(get("SUBSCRIBE_RATE_LIMIT", "5"), "SUBSCRIBE_RATE_LIMIT"),
        subscribe_rate_window_minutes=_positive_int(
            get("SUBSCRIBE_RATE_WINDOW_MINUTES", "10"), "SUBSCRIBE_RATE_WINDOW_MINUTES"
        ),
        trusted_proxy_count=_int_at_least(get("TRUSTED_PROXY_COUNT", "0"), "TRUSTED_PROXY_COUNT", 0),
        mail_console_outbox=_project_path(outbox) if outbox else None,
    )

    if config.mail_mode == "smtp":
        missing = [
            name
            for name, value in (("SMTP_HOST", config.smtp_host), ("MAIL_FROM", config.mail_from))
            if not value
        ]
        if missing:
            raise ConfigError(f"MAIL_MODE=smtp 에는 다음 값이 필요합니다: {', '.join(missing)}")
        # 구독 해지 링크 서명에 쓰이므로 실제 발송 시에는 기본값을 허용하지 않는다
        if config.secret_key in (DEFAULT_SECRET_KEY, "change-me"):
            raise ConfigError("MAIL_MODE=smtp 에서는 SECRET_KEY 를 임의의 긴 값으로 설정해야 합니다")

    return config
