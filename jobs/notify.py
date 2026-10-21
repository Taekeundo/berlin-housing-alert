"""알림 작업: 신규 매물을 활성 구독자 조건과 매칭해 이메일로 보낸다.

사용법: python -m jobs.notify

한 번 실행할 때의 순서
1. 이전 실행에서 'sending' 으로 남은 알림 → 'unknown' (중복 위험 때문에 재발송하지 않음)
2. 활성 구독자마다 조건에 맞는 신규 매물을 'pending' 으로 추가 (UNIQUE 로 중복 방지)
3. 구독자별로 대기·재시도 대상을 메일 한 통으로 묶어 발송
   'sending' 표시를 먼저 커밋한 뒤 발송하고, 결과에 따라 sent / console / failed / gave_up 기록
"""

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
        "알림 조건에 맞는 새 WBS 매물이 확인되었습니다. 신청은 각 원본 사이트에서 진행해 주세요.\n\n"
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
        with conn:
            storage.mark_notifications(conn, ids, "sending", now)

        subject, body, headers = render_email(config, subscriber, rows)
        try:
            mailer.send(subscriber["email"], subject, body, headers=headers)
        except Exception as error:
            with conn:
                storage.mark_notifications_failed(
                    conn, ids, f"{type(error).__name__}: {error}", config.mail_max_attempts, now
                )
            gave_up = sum(1 for row in rows if row["attempts"] + 1 >= config.mail_max_attempts)
            summary.gave_up += gave_up
            summary.failed += len(rows) - gave_up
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


def main():
    config = load_config()
    try:
        with exclusive_lock(config.database_path.with_name("notify.lock")):
            conn = storage.connect(config.database_path)
            storage.init_db(conn)
            summary = run_notifications(conn, create_mailer(config), config)
            conn.close()
    except AlreadyRunning:
        print("다른 알림 작업이 실행 중이라 종료합니다.")
        return 1

    mode = "실제 발송" if config.mail_mode == "smtp" else "console 출력만, 실제 발송 없음"
    print(
        f"알림 작업 ({mode}): 메일 {summary.emails}통, 신규 대기 {summary.queued}건, "
        f"발송 {summary.delivered}건, console {summary.console}건, 실패(재시도 예정) {summary.failed}건, "
        f"포기 {summary.gave_up}건, 마감으로 건너뜀 {summary.skipped}건, "
        f"결과 불명 처리 {summary.recovered_unknown}건"
    )
    if summary.recovered_unknown:
        print("주의: 이전 실행이 발송 도중 중단된 알림이 있습니다. notifications.status = 'unknown' 을 확인하세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
