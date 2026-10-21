import pytest

from config import PROJECT_ROOT, ConfigError, load_config


def test_defaults_use_console_mail_mode():
    config = load_config({})

    assert config.mail_mode == "console"
    assert config.database_path == PROJECT_ROOT / "data" / "app.db"
    assert config.close_after_missed_runs == 2
    assert config.mail_max_attempts == 5
    assert config.confirm_token_ttl_hours == 24
    assert config.unconfirmed_retention_days == 7


def test_smtp_mode_reads_settings():
    config = load_config(
        {
            "MAIL_MODE": "SMTP",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "465",
            "SMTP_USE_TLS": "false",
            "MAIL_FROM": "alerts@example.com",
            "SECRET_KEY": "a-long-random-test-secret",
        }
    )

    assert config.mail_mode == "smtp"
    assert config.smtp_host == "smtp.example.com"
    assert config.smtp_port == 465
    assert config.smtp_use_tls is False


def test_smtp_mode_requires_host():
    with pytest.raises(ConfigError, match="SMTP_HOST"):
        load_config({"MAIL_MODE": "smtp"})


def test_unknown_mail_mode_is_rejected():
    with pytest.raises(ConfigError, match="MAIL_MODE"):
        load_config({"MAIL_MODE": "sendgrid"})


def test_close_after_missed_runs_must_be_positive():
    with pytest.raises(ConfigError, match="CLOSE_AFTER_MISSED_RUNS"):
        load_config({"CLOSE_AFTER_MISSED_RUNS": "0"})


def test_base_url_trailing_slash_is_removed():
    config = load_config({"BASE_URL": "https://example.com/"})

    assert config.base_url == "https://example.com"


@pytest.mark.parametrize("secret", [None, "change-me", "dev-secret-key"])
def test_smtp_mode_requires_real_secret_key(secret):
    env = {"MAIL_MODE": "smtp", "SMTP_HOST": "smtp.example.com"}
    if secret:
        env["SECRET_KEY"] = secret

    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_config(env)


def test_rate_limit_and_proxy_defaults():
    config = load_config({})

    assert (config.subscribe_rate_limit, config.subscribe_rate_window_minutes) == (5, 10)
    assert config.trusted_proxy_count == 0
    assert config.mail_console_outbox is None


def test_trusted_proxy_count_may_be_zero_but_not_negative():
    assert load_config({"TRUSTED_PROXY_COUNT": "0"}).trusted_proxy_count == 0
    with pytest.raises(ConfigError, match="TRUSTED_PROXY_COUNT"):
        load_config({"TRUSTED_PROXY_COUNT": "-1"})
