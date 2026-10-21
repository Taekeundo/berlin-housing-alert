"""SQLite 스키마와 저장·조회 함수. 웹과 작업(jobs)은 이 모듈로만 DB에 접근한다."""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from districts import normalize_district

SCHEMA = """
CREATE TABLE IF NOT EXISTS collection_runs (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    listing_count INTEGER,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS listings (
    id                INTEGER PRIMARY KEY,
    source            TEXT NOT NULL,
    external_id       TEXT NOT NULL,
    url               TEXT NOT NULL,
    title             TEXT NOT NULL,
    address           TEXT,
    postal_code       TEXT,
    district_raw      TEXT,
    district          TEXT,
    rent_warm         REAL,
    rent_cold         REAL,
    size_m2           REAL,
    rooms             REAL,
    is_wbs            INTEGER NOT NULL CHECK (is_wbs IN (0, 1)),
    wbs_categories    TEXT NOT NULL DEFAULT '',
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    first_seen_run_id INTEGER NOT NULL REFERENCES collection_runs (id),
    missed_runs       INTEGER NOT NULL DEFAULT 0,
    is_active         INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    closed_at         TEXT,
    UNIQUE (source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_listings_active ON listings (is_active, is_wbs, district);

-- 개인정보 최소화: 이메일과 알림 조건, 처리에 필요한 시각만 저장한다.
-- 해지하면 행을 삭제한다. 토큰 원문은 저장하지 않는다.
CREATE TABLE IF NOT EXISTS subscribers (
    id                 INTEGER PRIMARY KEY,
    email              TEXT NOT NULL UNIQUE,
    districts          TEXT NOT NULL DEFAULT '',
    wbs_categories     TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL CHECK (status IN ('pending', 'active')),
    created_at         TEXT NOT NULL,
    confirmed_at       TEXT,
    confirm_token_hash TEXT UNIQUE,
    confirm_expires_at TEXT,
    last_email_sent_at TEXT,
    unsubscribe_salt   TEXT NOT NULL
);

-- 구독자별 매물 알림. UNIQUE 제약으로 같은 매물을 같은 구독자에게 두 번 넣지 않는다.
-- status:
--   pending  발송 대기
--   sending  발송 직전 표시. 다음 실행 시작 때 남아 있으면 결과를 알 수 없으므로 unknown 으로 바꾼다
--   sent     SMTP 서버가 수락함 (실제 발송)
--   console  console 모드에서 출력만 함 (실제 발송 아님)
--   failed   발송 실패. attempts 가 MAIL_MAX_ATTEMPTS 미만이면 다음 실행에서 재시도
--   gave_up  최대 시도 횟수 도달
--   unknown  발송 도중 중단되어 성공 여부를 알 수 없음. 중복 위험 때문에 자동 재시도하지 않음
--   skipped  발송 전에 매물이 마감됨
CREATE TABLE IF NOT EXISTS notifications (
    id            INTEGER PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers (id) ON DELETE CASCADE,
    listing_id    INTEGER NOT NULL REFERENCES listings (id) ON DELETE CASCADE,
    status        TEXT NOT NULL CHECK (status IN
                  ('pending', 'sending', 'sent', 'console', 'failed', 'gave_up', 'unknown', 'skipped')),
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    sent_at       TEXT,
    UNIQUE (subscriber_id, listing_id)
);

CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications (status, subscriber_id);
"""


@dataclass
class RunSummary:
    run_id: int
    new_ids: list[int] = field(default_factory=list)
    updated: int = 0
    reopened: int = 0
    missed: int = 0
    closed: int = 0


def connect(path):
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)


def start_run(conn, source, now):
    with conn:
        cursor = conn.execute(
            "INSERT INTO collection_runs (source, started_at, status) VALUES (?, ?, 'running')",
            (source, now),
        )
    return cursor.lastrowid


def fail_run(conn, run_id, error, now):
    """실패한 수집은 기록만 하고 listings 는 건드리지 않는다."""
    with conn:
        conn.execute(
            "UPDATE collection_runs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
            (now, error, run_id),
        )


def _listing_values(listing):
    return {
        "url": listing.url,
        "title": listing.title,
        "address": listing.address,
        "postal_code": listing.postal_code,
        "district_raw": listing.district_raw,
        "district": normalize_district(listing.district_raw),
        "rent_warm": listing.rent_warm,
        "rent_cold": listing.rent_cold,
        "size_m2": listing.size_m2,
        "rooms": listing.rooms,
        "is_wbs": int(listing.is_wbs),
        "wbs_categories": ",".join(listing.wbs_categories),
    }


def apply_successful_run(conn, run_id, source, listings, now, close_after_missed_runs, mark_missing=True):
    """검증을 통과한 정상 수집 결과를 한 트랜잭션으로 반영한다.

    - 처음 보는 매물: 신규로 추가
    - 다시 보인 매물: 정보 갱신, 누락 횟수 초기화, 마감 상태였다면 재활성화
    - 이번에 안 보인 활성 매물: 누락 횟수 +1, 기준 이상이면 마감
      (mark_missing=False 인 일부 목록 반영에서는 이 단계를 건너뛴다)
    """
    summary = RunSummary(run_id=run_id)
    with conn:
        existing = {
            row["external_id"]: row
            for row in conn.execute(
                "SELECT id, external_id, is_active FROM listings WHERE source = ?", (source,)
            )
        }
        seen_ids = set()
        for listing in listings:
            values = _listing_values(listing)
            row = existing.get(listing.external_id)
            if row is None:
                values.update(
                    source=source,
                    external_id=listing.external_id,
                    first_seen=now,
                    last_seen=now,
                    first_seen_run_id=run_id,
                )
                columns = ", ".join(values)
                placeholders = ", ".join(f":{name}" for name in values)
                cursor = conn.execute(
                    f"INSERT INTO listings ({columns}) VALUES ({placeholders})", values
                )
                summary.new_ids.append(cursor.lastrowid)
                seen_ids.add(cursor.lastrowid)
                continue

            if not row["is_active"]:
                summary.reopened += 1
            else:
                summary.updated += 1
            assignments = ", ".join(f"{name} = :{name}" for name in values)
            values.update(id=row["id"], last_seen=now)
            conn.execute(
                f"UPDATE listings SET {assignments}, last_seen = :last_seen, missed_runs = 0, "
                "is_active = 1, closed_at = NULL WHERE id = :id",
                values,
            )
            seen_ids.add(row["id"])

        for row in existing.values():
            if not mark_missing or row["id"] in seen_ids or not row["is_active"]:
                continue
            summary.missed += 1
            conn.execute("UPDATE listings SET missed_runs = missed_runs + 1 WHERE id = ?", (row["id"],))
            closed = conn.execute(
                "UPDATE listings SET is_active = 0, closed_at = ? WHERE id = ? AND missed_runs >= ?",
                (now, row["id"], close_after_missed_runs),
            ).rowcount
            summary.closed += closed

        conn.execute(
            "UPDATE collection_runs SET status = 'success', finished_at = ?, listing_count = ? "
            "WHERE id = ?",
            (now, len(listings), run_id),
        )
    return summary


UNKNOWN = "unknown"


def listing_filter(districts=(), wbs_categories=(), include_non_wbs=False, table="listings"):
    """매물 필터 조건을 (WHERE 절 목록, 파라미터) 로 만든다. 목록 화면과 알림이 함께 쓴다.

    - districts: Bezirk 이름 목록. UNKNOWN 은 지역을 정규화하지 못한 매물
    - wbs_categories: 등급 목록. UNKNOWN 은 WBS 매물이지만 등급 표기가 없는 매물.
      등급 표기가 없는 매물을 특정 등급으로 간주하지 않는다.
    - include_non_wbs: False 면 WBS 매물만
    빈 목록은 해당 조건으로 거르지 않는다는 뜻이다.
    """
    where = [f"{table}.is_active = 1"]
    params = []

    if not include_non_wbs:
        where.append(f"{table}.is_wbs = 1")

    if districts:
        named = [d for d in districts if d != UNKNOWN]
        parts = []
        if named:
            parts.append(f"{table}.district IN ({', '.join('?' * len(named))})")
            params.extend(named)
        if UNKNOWN in districts:
            parts.append(f"{table}.district IS NULL")
        where.append(f"({' OR '.join(parts)})")

    if wbs_categories:
        parts = []
        for category in wbs_categories:
            if category == UNKNOWN:
                parts.append(f"({table}.is_wbs = 1 AND {table}.wbs_categories = '')")
            else:
                parts.append(f"(',' || {table}.wbs_categories || ',') LIKE ?")
                params.append(f"%,{category},%")
        where.append(f"({' OR '.join(parts)})")

    return where, params


def list_active_listings(conn, districts=(), wbs_categories=(), include_non_wbs=False):
    """활성 매물을 최신순으로 조회한다. 조건은 listing_filter 참고."""
    where, params = listing_filter(districts, wbs_categories, include_non_wbs)
    sql = f"SELECT * FROM listings WHERE {' AND '.join(where)} ORDER BY first_seen DESC, id DESC"
    return conn.execute(sql, params).fetchall()


def last_successful_run(conn):
    return conn.execute(
        "SELECT * FROM collection_runs WHERE status = 'success' ORDER BY finished_at DESC, id DESC LIMIT 1"
    ).fetchone()


def get_listing(conn, listing_id):
    return conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()


def get_listing_by_external_id(conn, source, external_id):
    return conn.execute(
        "SELECT * FROM listings WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def get_run(conn, run_id):
    return conn.execute("SELECT * FROM collection_runs WHERE id = ?", (run_id,)).fetchone()


# --- subscribers -------------------------------------------------------------


def get_subscriber(conn, subscriber_id):
    return conn.execute("SELECT * FROM subscribers WHERE id = ?", (subscriber_id,)).fetchone()


def get_subscriber_by_email(conn, email):
    return conn.execute("SELECT * FROM subscribers WHERE email = ?", (email,)).fetchone()


def get_subscriber_by_confirm_hash(conn, token_hash):
    return conn.execute(
        "SELECT * FROM subscribers WHERE confirm_token_hash = ?", (token_hash,)
    ).fetchone()


def insert_pending_subscriber(conn, email, districts, wbs_categories, unsubscribe_salt, now):
    cursor = conn.execute(
        "INSERT INTO subscribers (email, districts, wbs_categories, status, created_at, unsubscribe_salt) "
        "VALUES (?, ?, ?, 'pending', ?, ?)",
        (email, districts, wbs_categories, now, unsubscribe_salt),
    )
    return cursor.lastrowid


def update_pending_preferences(conn, subscriber_id, districts, wbs_categories):
    conn.execute(
        "UPDATE subscribers SET districts = ?, wbs_categories = ? WHERE id = ? AND status = 'pending'",
        (districts, wbs_categories, subscriber_id),
    )


def set_confirm_token(conn, subscriber_id, token_hash, expires_at, now):
    conn.execute(
        "UPDATE subscribers SET confirm_token_hash = ?, confirm_expires_at = ?, last_email_sent_at = ? "
        "WHERE id = ?",
        (token_hash, expires_at, now, subscriber_id),
    )


def mark_email_sent(conn, subscriber_id, now):
    conn.execute("UPDATE subscribers SET last_email_sent_at = ? WHERE id = ?", (now, subscriber_id))


def activate_subscriber(conn, subscriber_id, now):
    """인증 토큰을 지우며 활성화한다. 토큰이 지워지므로 같은 링크는 재사용할 수 없다."""
    return conn.execute(
        "UPDATE subscribers SET status = 'active', confirmed_at = ?, confirm_token_hash = NULL, "
        "confirm_expires_at = NULL WHERE id = ? AND status = 'pending'",
        (now, subscriber_id),
    ).rowcount


def delete_subscriber(conn, subscriber_id):
    return conn.execute("DELETE FROM subscribers WHERE id = ?", (subscriber_id,)).rowcount


def delete_unconfirmed_before(conn, cutoff):
    return conn.execute(
        "DELETE FROM subscribers WHERE status = 'pending' "
        "AND COALESCE(last_email_sent_at, created_at) < ?",
        (cutoff,),
    ).rowcount


# --- notifications -----------------------------------------------------------


def list_active_subscribers(conn):
    return conn.execute("SELECT * FROM subscribers WHERE status = 'active' ORDER BY id").fetchall()


def mark_interrupted_as_unknown(conn, now):
    """이전 실행에서 sending 으로 남은 알림을 unknown 으로 바꾸고 건수를 반환한다."""
    return conn.execute(
        "UPDATE notifications SET status = 'unknown', updated_at = ?, "
        "last_error = '발송 도중 중단되어 성공 여부를 알 수 없음' WHERE status = 'sending'",
        (now,),
    ).rowcount


def enqueue_notifications(conn, subscriber, districts, wbs_categories, now):
    """구독자 조건에 맞는 신규 매물을 pending 으로 추가하고 추가 건수를 반환한다.

    대상: 활성 WBS 매물 중
    - 구독 인증 시각 이후(같은 초 포함, first_seen >= confirmed_at) 처음 확인된 매물.
      first_seen 은 그 매물을 처음 본 수집이 성공한 뒤 DB 에 반영하기 직전 시각이다. 두 값은 모두 초 단위 UTC
      ISO 문자열(+00:00)이라 문자열 비교가 시간 순서와 같다. 같은 초는 '인증 이후'로 보아
      알림을 놓치지 않는 쪽을 택한다.
    - 공급처의 첫 정상 수집(기준 수집)에서 확인된 매물은 제외
      (처음 DB를 채울 때 기존 매물이 한꺼번에 신규로 발송되는 것 방지)
    """
    where, params = listing_filter(districts, wbs_categories, include_non_wbs=False)
    where += [
        "listings.first_seen >= ?",
        "listings.first_seen_run_id <> ("
        "SELECT MIN(r.id) FROM collection_runs r "
        "WHERE r.source = listings.source AND r.status = 'success')",
    ]
    params.append(subscriber["confirmed_at"])
    sql = (
        "INSERT OR IGNORE INTO notifications (subscriber_id, listing_id, status, created_at, updated_at) "
        f"SELECT ?, listings.id, 'pending', ?, ? FROM listings WHERE {' AND '.join(where)}"
    )
    return conn.execute(sql, [subscriber["id"], now, now, *params]).rowcount


def due_notifications(conn, max_attempts):
    """발송할 알림(대기 중이거나 재시도 가능한 실패)을 구독자·매물 정보와 함께 반환한다."""
    return conn.execute(
        "SELECT n.id AS notification_id, n.subscriber_id, n.status AS notification_status, "
        "n.attempts, l.* FROM notifications n "
        "JOIN subscribers s ON s.id = n.subscriber_id "
        "JOIN listings l ON l.id = n.listing_id "
        "WHERE s.status = 'active' AND (n.status = 'pending' OR (n.status = 'failed' AND n.attempts < ?)) "
        "ORDER BY n.subscriber_id, l.first_seen, l.id",
        (max_attempts,),
    ).fetchall()


def _set_status(conn, ids, sql, params):
    if ids:
        conn.execute(f"{sql} WHERE id IN ({', '.join('?' * len(ids))})", [*params, *ids])


def mark_notifications(conn, ids, status, now):
    _set_status(conn, ids, "UPDATE notifications SET status = ?, updated_at = ?", (status, now))


def mark_notifications_delivered(conn, ids, status, now):
    _set_status(
        conn,
        ids,
        "UPDATE notifications SET status = ?, attempts = attempts + 1, sent_at = ?, updated_at = ?, "
        "last_error = NULL",
        (status, now, now),
    )


def mark_notifications_failed(conn, ids, error, max_attempts, now):
    _set_status(
        conn,
        ids,
        "UPDATE notifications SET attempts = attempts + 1, last_error = ?, updated_at = ?, "
        "status = CASE WHEN attempts + 1 >= ? THEN 'gave_up' ELSE 'failed' END",
        (error, now, max_attempts),
    )


def notification_counts(conn):
    return dict(conn.execute("SELECT status, COUNT(*) FROM notifications GROUP BY status").fetchall())
