"""정리 작업: 보관 기간이 지난 미인증 구독 신청을 삭제한다.

사용법: python -m jobs.cleanup
"""

import sys

import storage
from config import load_config
from subscriptions import purge_unconfirmed


def main():
    config = load_config()
    conn = storage.connect(config.database_path)
    storage.init_db(conn)
    deleted = purge_unconfirmed(conn, config.unconfirmed_retention_days)
    conn.close()
    print(f"미인증 구독 신청 {deleted}건 삭제 (보관 기간 {config.unconfirmed_retention_days}일)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
