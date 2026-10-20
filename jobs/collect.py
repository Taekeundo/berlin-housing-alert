"""수집 작업: 수집기 실행 → 정상 수집 검증 → DB 반영.

사용법: python -m jobs.collect [수집기 이름]   (기본값: synthetic)
"""

import fcntl
import sys
from datetime import datetime, timezone

from collectors import get_collector
from collectors.base import validate_result
from config import load_config
import storage


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_collection(conn, collector, close_after_missed_runs, now=None):
    """수집을 한 번 실행한다. 정상 수집이면 RunSummary, 실패면 None 을 반환한다."""
    now = now or utc_now()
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
        conn, run_id, collector.name, result.listings, now, close_after_missed_runs
    )


def main(argv):
    source = argv[1] if len(argv) > 1 else "synthetic"
    config = load_config()
    try:
        collector = get_collector(source)
    except ValueError as error:
        print(error)
        return 2

    lock_path = config.database_path.with_name("collect.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("다른 수집 작업이 실행 중이라 종료합니다.")
            return 1

        conn = storage.connect(config.database_path)
        storage.init_db(conn)
        summary = run_collection(conn, collector, config.close_after_missed_runs)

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
