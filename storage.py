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


def apply_successful_run(conn, run_id, source, listings, now, close_after_missed_runs):
    """검증을 통과한 정상 수집 결과를 한 트랜잭션으로 반영한다.

    - 처음 보는 매물: 신규로 추가
    - 다시 보인 매물: 정보 갱신, 누락 횟수 초기화, 마감 상태였다면 재활성화
    - 이번에 안 보인 활성 매물: 누락 횟수 +1, 기준 이상이면 마감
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
            if row["id"] in seen_ids or not row["is_active"]:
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


def list_active_listings(conn, districts=(), wbs_categories=(), include_non_wbs=False):
    """활성 매물을 최신순으로 조회한다.

    - districts: Bezirk 이름 목록. UNKNOWN 은 지역을 정규화하지 못한 매물
    - wbs_categories: 등급 목록. UNKNOWN 은 WBS 매물이지만 등급 표기가 없는 매물.
      등급 표기가 없는 매물을 특정 등급으로 간주하지 않는다.
    - include_non_wbs: False 면 WBS 매물만
    빈 목록은 해당 조건으로 거르지 않는다는 뜻이다.
    """
    where = ["is_active = 1"]
    params = []

    if not include_non_wbs:
        where.append("is_wbs = 1")

    if districts:
        named = [d for d in districts if d != UNKNOWN]
        parts = []
        if named:
            parts.append(f"district IN ({', '.join('?' * len(named))})")
            params.extend(named)
        if UNKNOWN in districts:
            parts.append("district IS NULL")
        where.append(f"({' OR '.join(parts)})")

    if wbs_categories:
        parts = []
        for category in wbs_categories:
            if category == UNKNOWN:
                parts.append("(is_wbs = 1 AND wbs_categories = '')")
            else:
                parts.append("(',' || wbs_categories || ',') LIKE ?")
                params.append(f"%,{category},%")
        where.append(f"({' OR '.join(parts)})")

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
