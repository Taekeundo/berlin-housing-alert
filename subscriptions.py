"""이메일 구독 신청, 인증(Double Opt-in), 해지.

- 인증 토큰: secrets 로 생성하고 DB에는 SHA-256 해시와 만료 시각만 저장한다.
  인증에 성공하면 해시를 지워 같은 링크를 다시 쓸 수 없다.
- 해지 토큰: SECRET_KEY 와 구독자별 salt 로 만든 HMAC. DB에는 salt 만 저장하며,
  알림 메일마다 같은 해지 링크를 다시 만들 수 있다.
- 신청 결과는 이메일 존재 여부와 상관없이 같은 응답을 주어 가입 여부가 드러나지 않게 한다.
"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import storage
from collectors.base import WBS_CATEGORIES
from districts import BEZIRKE

# 같은 주소로 메일이 연달아 발송되는 것을 막는 간격
RESEND_COOLDOWN = timedelta(minutes=10)

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DISTRICT_OPTIONS = (*BEZIRKE, storage.UNKNOWN)
CATEGORY_OPTIONS = (*WBS_CATEGORIES, storage.UNKNOWN)


class InvalidSubscription(ValueError):
    pass


@dataclass(frozen=True)
class Preferences:
    districts: tuple[str, ...] = ()
    wbs_categories: tuple[str, ...] = ()


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(raw):
    email = (raw or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise InvalidSubscription("올바른 이메일 주소를 입력해 주세요.")
    return email


def make_preferences(districts, categories):
    """허용된 값만 남기고 정해진 순서로 정렬한다. 빈 값은 '전체'를 뜻한다."""
    return Preferences(
        districts=tuple(d for d in DISTRICT_OPTIONS if d in set(districts)),
        wbs_categories=tuple(c for c in CATEGORY_OPTIONS if c in set(categories)),
    )


def parse_preferences(row):
    split = lambda value: tuple(v for v in value.split(",") if v)
    return Preferences(districts=split(row["districts"]), wbs_categories=split(row["wbs_categories"]))


def describe_preferences(preferences):
    districts = ", ".join("지역 미확인" if d == storage.UNKNOWN else d for d in preferences.districts)
    categories = ", ".join(
        "등급 미표기" if c == storage.UNKNOWN else f"WBS {c}" for c in preferences.wbs_categories
    )
    return f"지역: {districts or '전체'}\nWBS 등급: {categories or '전체'}"


def unsubscribe_token(secret_key, subscriber_id, salt):
    message = f"unsubscribe:{subscriber_id}:{salt}".encode("utf-8")
    return hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def unsubscribe_url(config, subscriber):
    token = unsubscribe_token(config.secret_key, subscriber["id"], subscriber["unsubscribe_salt"])
    return f"{config.base_url}/unsubscribe?{urlencode({'s': subscriber['id'], 't': token})}"


def confirm_url(config, token):
    return f"{config.base_url}/confirm?{urlencode({'token': token})}"


def _cooldown_active(row, now):
    sent = row["last_email_sent_at"]
    return sent is not None and now - datetime.fromisoformat(sent) < RESEND_COOLDOWN


def _send_confirmation(conn, mailer, config, subscriber_id, email, preferences, now):
    token = secrets.token_urlsafe(32)
    expires = now + timedelta(hours=config.confirm_token_ttl_hours)
    storage.set_confirm_token(conn, subscriber_id, hash_token(token), _iso(expires), _iso(now))
    mailer.send(
        email,
        "[Berlin Housing Alert] 이메일 주소를 확인해 주세요",
        "WBS 매물 알림 신청을 받았습니다.\n\n"
        f"{describe_preferences(preferences)}\n\n"
        f"아래 링크에서 신청을 확인하면 알림이 시작됩니다. 링크는 {config.confirm_token_ttl_hours}시간 동안 유효합니다.\n"
        f"{confirm_url(config, token)}\n\n"
        "직접 신청하지 않았다면 이 메일을 무시하세요. 확인하지 않은 신청은 자동으로 삭제됩니다.",
    )


def _send_already_subscribed(conn, mailer, config, subscriber, now):
    storage.mark_email_sent(conn, subscriber["id"], _iso(now))
    mailer.send(
        subscriber["email"],
        "[Berlin Housing Alert] 이미 알림을 받고 있습니다",
        "이 주소로 새 알림 신청이 들어왔지만, 이미 구독 중이라 기존 조건을 유지합니다.\n\n"
        f"{describe_preferences(parse_preferences(subscriber))}\n\n"
        "조건을 바꾸려면 구독을 해지한 뒤 다시 신청해 주세요.\n"
        f"구독 해지: {unsubscribe_url(config, subscriber)}",
    )


def request_subscription(conn, mailer, config, raw_email, districts, categories, now=None):
    """구독을 신청한다. 메일 발송에 실패하면 DB 변경도 되돌리고 예외를 그대로 올린다.

    - 새 주소: 인증 대기 상태로 저장하고 인증 메일 발송
    - 인증 대기 중인 주소: 재발송 간격이 지났으면 조건을 갱신하고 새 토큰으로 다시 발송
      (이전 링크는 무효가 된다). 간격 안이면 아무것도 바꾸지 않는다.
      조건은 반드시 새 인증 메일과 함께 바뀌어야, 메일에 적힌 조건과 인증 후 적용되는 조건이 같다.
    - 이미 구독 중인 주소: 조건은 바꾸지 않고, 재발송 간격이 지났으면 안내 메일만 발송
    """
    now = now or utc_now()
    email = normalize_email(raw_email)
    preferences = make_preferences(districts, categories)
    joined = lambda values: ",".join(values)

    with conn:
        row = storage.get_subscriber_by_email(conn, email)
        if row is None:
            subscriber_id = storage.insert_pending_subscriber(
                conn,
                email,
                joined(preferences.districts),
                joined(preferences.wbs_categories),
                secrets.token_hex(16),
                _iso(now),
            )
            _send_confirmation(conn, mailer, config, subscriber_id, email, preferences, now)
        elif row["status"] == "pending":
            if not _cooldown_active(row, now):
                storage.update_pending_preferences(
                    conn, row["id"], joined(preferences.districts), joined(preferences.wbs_categories)
                )
                _send_confirmation(conn, mailer, config, row["id"], email, preferences, now)
        elif not _cooldown_active(row, now):
            _send_already_subscribed(conn, mailer, config, row, now)


def find_pending_by_token(conn, token, now=None):
    """유효한(존재하고 만료되지 않은) 인증 토큰이면 구독자 행을, 아니면 None 을 반환한다."""
    if not token:
        return None
    now = now or utc_now()
    row = storage.get_subscriber_by_confirm_hash(conn, hash_token(token))
    if row is None or row["status"] != "pending":
        return None
    if datetime.fromisoformat(row["confirm_expires_at"]) <= now:
        return None
    return row


def confirm_subscription(conn, token, now=None):
    """토큰이 유효하면 구독을 활성화하고 구독자 행을, 아니면 None 을 반환한다."""
    now = now or utc_now()
    with conn:
        row = find_pending_by_token(conn, token, now)
        if row is None or not storage.activate_subscriber(conn, row["id"], _iso(now)):
            return None
    return storage.get_subscriber(conn, row["id"])


def find_by_unsubscribe_token(conn, config, subscriber_id, token):
    try:
        subscriber_id = int(subscriber_id)
    except (TypeError, ValueError):
        return None
    row = storage.get_subscriber(conn, subscriber_id)
    if row is None or not token:
        return None
    expected = unsubscribe_token(config.secret_key, row["id"], row["unsubscribe_salt"])
    return row if hmac.compare_digest(expected, token) else None


def unsubscribe(conn, config, subscriber_id, token):
    """해지 토큰이 맞으면 구독자 정보를 삭제하고 True 를 반환한다."""
    with conn:
        row = find_by_unsubscribe_token(conn, config, subscriber_id, token)
        if row is None:
            return False
        return storage.delete_subscriber(conn, row["id"]) == 1


def purge_unconfirmed(conn, retention_days, now=None):
    """보관 기간이 지난 미인증 신청을 삭제하고 삭제 건수를 반환한다."""
    now = now or utc_now()
    with conn:
        return storage.delete_unconfirmed_before(conn, _iso(now - timedelta(days=retention_days)))
