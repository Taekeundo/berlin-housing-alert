"""수집 작업: 수집기 실행 → 정상 수집 검증 → DB 반영.

사용법: python -m jobs.collect [수집기 이름]   (기본값: synthetic)
"""

import sys
from datetime import datetime, timezone

from collectors import get_collector
from collectors.base import validate_result
from config import load_config
from jobs.lock import AlreadyRunning, exclusive_lock
import storage


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_collection(conn, collector, close_after_missed_runs, now=None, clock=utc_now):
    """수집을 한 번 실행한다. 정상 수집이면 RunSummary, 실패면 None 을 반환한다.

    시각은 두 번 잰다.
    - collection_runs.started_at: 수집 시작 시각
    - first_seen / last_seen / finished_at: 수집이 성공한 뒤 DB 에 반영하기 직전 시각.
      긴 수집 도중 구독 인증을 마친 사용자도, 그 수집에서 새로 발견된 매물을 알림으로 받게 된다.
    now 를 주면 두 시각 모두 그 값을 쓴다 (테스트용).
    """
    if now is not None:
        clock = lambda: now
    now = clock()
    run_id = storage.start_run(conn, collector.name, now)
    try:
        result = collector.collect()
    except Exception as error:  # 어떤 실패든 마감 판단에 쓰지 않도록 기록만 한다
        storage.fail_run(conn, run_id, f"{type(error).__name__}: {error}", now)
        return None

    errors = validate_result(result, collector.name)
    if errors:
        storage.fail_run(conn, run_id, "; ".join(errors), now)
        return None

    return storage.apply_successful_run(
        conn,
        run_id,
        collector.name,
        result.listings,
        clock(),
        close_after_missed_runs,
        mark_missing=not result.partial,
    )


def main(argv):
    source = argv[1] if len(argv) > 1 else "synthetic"
    config = load_config()
    try:
        collector = get_collector(source)
    except ValueError as error:
        print(error)
        return 2

    try:
        with exclusive_lock(config.database_path.with_name("collect.lock")):
            conn = storage.connect(config.database_path)
            storage.init_db(conn)
            summary = run_collection(conn, collector, config.close_after_missed_runs)
    except AlreadyRunning:
        print("다른 수집 작업이 실행 중이라 종료합니다.")
        return 1

    if summary is None:
        print(f"[{source}] 수집 실패. collection_runs 테이블의 error 를 확인하세요.")
        return 1
    print(
        f"[{source}] 정상 수집: 신규 {len(summary.new_ids)}, 유지 {summary.updated}, "
        f"재활성 {summary.reopened}, 누락 {summary.missed}, 마감 {summary.closed}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
