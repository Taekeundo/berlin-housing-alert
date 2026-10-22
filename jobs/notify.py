"""알림 작업: 신규 매물을 활성 구독자 조건과 매칭해 이메일로 보낸다.

사용법: python -m jobs.notify

한 번 실행할 때의 순서
1. 이전 실행에서 'sending' 으로 남은 알림 → 'unknown' (중복 위험 때문에 재발송하지 않음)
2. 활성 구독자마다 조건에 맞는 신규 매물을 'pending' 으로 추가 (UNIQUE 로 중복 방지)
3. 구독자별로 대기·재시도 대상을 메일 한 통으로 묶어 발송
   메일 내용을 먼저 만들고(실패하면 '발송 전 오류'로 failed), 'sending' 표시를 커밋한 직후 발송한다.
   'sending' 과 발송 사이에는 발송 호출 외의 작업이 없으므로, unknown 은 발송 중 중단된 경우만 뜻한다.

종료 코드 (cron·systemd 가 실패를 감지할 수 있도록)
    0  정상 (다른 알림 작업이 실행 중이라 건너뛴 경우 포함)
    1  예기치 않은 오류 (DB 오류 등. 파이썬 기본값)
    2  일부 발송 실패, 다음 실행에서 재시도 예정 (일시적 오류일 수 있음)
    3  운영자 확인 필요: 이번 실행에서 gave_up(재시도 포기) 또는 unknown(발송 여부 불명) 발생
한 구독자의 발송 실패는 다른 구독자 발송을 막지 않는다.

로그에는 이메일 주소를 남기지 않고 구독자 ID와 건수만 남긴다.
"""

import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import groupby

import storage
import subscriptions
from collectors.synthetic import is_test_listing
from config import load_config
from formatting import decimal, euro
from jobs.lock import AlreadyRunning, exclusive_lock
from mailer import create_mailer

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_RETRY_PENDING = 2
EXIT_ATTENTION = 3


@dataclass
class NotifySummary:
    recovered_unknown: int = 0
    queued: int = 0
    emails: int = 0
    delivered: int = 0
    console: int = 0
    failed: int = 0
    gave_up: int = 0
    skipped: int = 0


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def exit_code(summary):
    if summary.gave_up or summary.recovered_unknown:
        return EXIT_ATTENTION
    if summary.failed:
        return EXIT_RETRY_PENDING
    return EXIT_OK


def _record_failure(conn, summary, config, rows, ids, error, now):
    with conn:
        storage.mark_notifications_failed(conn, ids, error, config.mail_max_attempts, now)
    gave_up = sum(1 for row in rows if row["attempts"] + 1 >= config.mail_max_attempts)
    summary.gave_up += gave_up
    summary.failed += len(rows) - gave_up


def _listing_block(index, listing):
    district = listing["district"] or "지역 미확인"
    if listing["district_raw"] and listing["district_raw"] != listing["district"]:
        district += f" ({listing['district_raw']})"
    location = f"{district} · {listing['address']}" if listing["address"] else district
    categories = listing["wbs_categories"]
    wbs = ", ".join(categories.split(",")) if categories else "등급 미표기 (원본 확인 필요)"
    size = f"{decimal(listing['size_m2'])} m²" if listing["size_m2"] else "–"
    test = is_test_listing(listing["source"], listing["url"])
    title = f"[테스트 매물] {listing['title']}" if test else listing["title"]
    link = "없음 (개발용 합성 매물)" if test else listing["url"]
    return (
        f"{index}. {title}\n"
        f"   {location}\n"
        f"   WBS: {wbs}\n"
        f"   월세(관리비 포함) {euro(listing['rent_warm'])} · {size} · 방 {decimal(listing['rooms'])}\n"
        f"   원본: {link}"
    )


def render_email(config, subscriber, listings):
    unsubscribe = subscriptions.unsubscribe_url(config, subscriber)
    subject = f"[Berlin Housing Alert] 새 WBS 매물 {len(listings)}건"
    blocks = "\n\n".join(_listing_block(i, listing) for i, listing in enumerate(listings, 1))
    body = (
        "알림 조건에 맞는 새 WBS 매물이 확인되었습니다. 신청은 각 원본 사이트에서 진행해 주세요.\n"
        "WBS 등급은 원본 표기를 정리한 것으로 실제 신청 자격을 보장하지 않습니다.\n\n"
        f"{blocks}\n\n"
        "---\n"
        f"알림 조건\n{subscriptions.describe_preferences(subscriptions.parse_preferences(subscriber))}\n\n"
        f"구독 해지: {unsubscribe}\n"
    )
    headers = {"List-Unsubscribe": f"<{unsubscribe}>"}
    return subject, body, headers


def run_notifications(conn, mailer, config, now=None):
    now = now or utc_now()
    summary = NotifySummary()

    with conn:
        summary.recovered_unknown = storage.mark_interrupted_as_unknown(conn, now)
        for subscriber in storage.list_active_subscribers(conn):
            preferences = subscriptions.parse_preferences(subscriber)
            summary.queued += storage.enqueue_notifications(
                conn, subscriber, preferences.districts, preferences.wbs_categories, now
            )

    due = storage.due_notifications(conn, config.mail_max_attempts)
    for subscriber_id, rows in groupby(due, key=lambda row: row["subscriber_id"]):
        rows = list(rows)
        closed = [row["notification_id"] for row in rows if not row["is_active"]]
        rows = [row for row in rows if row["is_active"]]
        with conn:
            storage.mark_notifications(conn, closed, "skipped", now)
        summary.skipped += len(closed)
        if not rows:
            continue

        subscriber = storage.get_subscriber(conn, subscriber_id)
        if subscriber is None or subscriber["status"] != "active":
            continue  # 처리 도중 해지된 경우. 해지 시 알림 행도 함께 삭제된다

        ids = [row["notification_id"] for row in rows]
        try:
            subject, body, headers = render_email(config, subscriber, rows)
        except Exception as error:
            # 아직 발송하지 않았으므로 확실한 실패다. unknown 이 되지 않는다.
            log.error("구독자 %s: 메일 내용 생성 실패 (발송 전) %s", subscriber_id, type(error).__name__)
            _record_failure(
                conn, summary, config, rows, ids, f"발송 전 오류: {type(error).__name__}: {error}", now
            )
            continue

        with conn:
            storage.mark_notifications(conn, ids, "sending", now)
        try:
            mailer.send(subscriber["email"], subject, body, headers=headers)
        except Exception as error:
            log.warning("구독자 %s: 발송 실패 %s (%d건)", subscriber_id, type(error).__name__, len(ids))
            _record_failure(conn, summary, config, rows, ids, f"발송 오류: {type(error).__name__}: {error}", now)
            continue

        status = "sent" if mailer.delivers else "console"
        with conn:
            storage.mark_notifications_delivered(conn, ids, status, now)
        summary.emails += 1
        if mailer.delivers:
            summary.delivered += len(ids)
        else:
            summary.console += len(ids)

    return summary


def report(summary, counts, mail_mode):
    mode = "실제 발송" if mail_mode == "smtp" else "console 출력만, 실제 발송 없음"
    log.info(
        "알림 작업 (%s): 메일 %d통, 신규 대기 %d건, 발송 %d건, console %d건, 실패(재시도 예정) %d건, "
        "포기 %d건, 마감으로 건너뜀 %d건, 결과 불명 처리 %d건",
        mode, summary.emails, summary.queued, summary.delivered, summary.console,
        summary.failed, summary.gave_up, summary.skipped, summary.recovered_unknown,
    )
    if summary.failed:
        log.warning("발송 실패 %d건은 다음 실행에서 재시도합니다.", summary.failed)
    if summary.gave_up:
        log.error("최대 시도 횟수에 도달해 %d건의 발송을 포기했습니다 (status='gave_up').", summary.gave_up)
    if summary.recovered_unknown:
        log.error(
            "이전 실행이 발송 도중 중단되어 %d건의 발송 여부를 알 수 없습니다 (status='unknown'). "
            "중복 위험 때문에 자동 재발송하지 않습니다.",
            summary.recovered_unknown,
        )
    unresolved = {status: counts.get(status, 0) for status in ("gave_up", "unknown")}
    if any(unresolved.values()):
        log.warning("누적 미해결 알림: gave_up %d건, unknown %d건", unresolved["gave_up"], unresolved["unknown"])


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    try:
        with exclusive_lock(config.database_path.with_name("notify.lock")):
            conn = storage.connect(config.database_path)
            storage.init_db(conn)
            summary = run_notifications(conn, create_mailer(config), config)
            counts = storage.notification_counts(conn)
            conn.close()
    except AlreadyRunning:
        log.info("다른 알림 작업이 실행 중이라 이번 실행은 건너뜁니다.")
        return EXIT_OK

    report(summary, counts, config.mail_mode)
    return exit_code(summary)


if __name__ == "__main__":
    sys.exit(main())
