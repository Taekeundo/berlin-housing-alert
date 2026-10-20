# MVP 설계 메모

README의 Phase 1 MVP를 구현하기 위한 설계 결정을 기록합니다.
구현이 진행되면서 확인된 사실에 따라 갱신합니다.

## 구성 요소

| 위치 | 역할 | 의존 |
| --- | --- | --- |
| `collectors/` | 사이트별 수집기. `fetch() -> list[Listing]` 만 구현 | 외부 사이트 |
| `storage.py` | SQLite 스키마와 저장·조회 함수 | sqlite3 |
| `jobs/collect.py` | 수집기 실행 → 정상 수집 검증 → DB 반영 | collectors, storage |
| `jobs/notify.py` | 신규 매물 × 구독 지역 매칭 → 발송 | storage, mailer |
| `mailer.py` | `console`(기본) / `smtp` 발송 | config |
| `web/` | Flask: 매물 목록, 지역 필터, 구독·해지 | storage |

웹은 수집기를 import하지 않습니다. 둘은 DB로만 연결됩니다.
주기 실행은 cron에서 `python -m jobs.collect && python -m jobs.notify` 로 합니다.

## 데이터 모델 (초안)

### listings

| 컬럼 | 설명 |
| --- | --- |
| `source`, `external_id` | 출처 사이트와 사이트 내 ID. 함께 UNIQUE |
| `title`, `address`, `url` | 원본 정보. 신청은 `url`(원본 사이트)에서 진행 |
| `district_raw` | 원본 사이트에 표기된 지역명 그대로 |
| `district` | 정규화된 베를린 Bezirk. 매핑 실패 시 NULL |
| `rent`, `size_m2`, `rooms` | 숫자 값. 없으면 NULL |
| `is_wbs` | WBS 필요 여부 (0/1) |
| `wbs_categories` | WBS 등급 목록 (예: `100,140`). 형식은 2단계에서 실제 데이터를 보고 확정 |
| `first_seen`, `last_seen` | 처음·마지막으로 정상 수집에서 확인된 시각 |
| `missed_runs` | 연속된 정상 수집에서 누락된 횟수 |
| `is_active`, `closed_at` | 마감 여부와 마감 처리 시각 |

### collection_runs

수집 실행마다 한 행을 남깁니다: `source`, `started_at`, `finished_at`, `status`(`success`/`failed`), `listing_count`, `error`.

### subscribers

`email`, 선택 지역(정규화된 `district` 기준), `confirmed_at`, 확인·해지용 토큰.

### notifications

`(subscriber_id, listing_id)` UNIQUE. `status`(`pending`/`sending`/`sent`/`failed`), `attempts`, `last_error`, `sent_at`.

## 결정 1. 수집 실패를 마감으로 판단하지 않는다

- 수집 실행은 다음을 모두 만족할 때만 **정상 수집**으로 기록합니다.
  - HTTP 응답이 성공이고 예외 없이 끝남
  - 매물 목록 영역이 페이지에 존재함 (페이지 구조 변경 감지)
  - 각 매물에 필수 필드(`external_id`, `url`, `title`)가 있음
  - 결과가 0건이면 페이지에 "매물 없음" 표시가 명시적으로 있을 때만 정상으로 인정
  - 구체적인 판별 기준은 2단계에서 실제 WBM 페이지를 보고 확정
- 실패한 수집은 `collection_runs`에 `failed`로 남기고, `listings`는 **전혀 건드리지 않습니다**.
- 정상 수집일 때만:
  - 보인 매물: `last_seen` 갱신, `missed_runs = 0`. 마감 상태였다면 다시 활성화
  - 안 보인 활성 매물: `missed_runs += 1`
  - `missed_runs >= CLOSE_AFTER_MISSED_RUNS`(기본 2)이면 `is_active = 0`, `closed_at` 기록
- 신규 매물 = 정상 수집에서 처음 등장한 `(source, external_id)`.

## 결정 2. 이메일 재시도와 중복 방지

- 알림 작업은 확인된 구독자의 지역과 맞는 신규 매물마다 `notifications` 행을 `INSERT OR IGNORE`로 만듭니다.
  UNIQUE 제약 때문에 같은 매물이 같은 사람에게 두 번 큐에 들어가지 않습니다.
- 구독 확인 시점 **이후** 처음 수집된 매물만 대상으로 합니다. (구독하자마자 기존 매물 전체가 발송되는 것 방지)
- 구독자별로 `pending` + 재시도 가능한 `failed` 행을 메일 한 통으로 묶어 보냅니다.
  1. 발송 직전에 해당 행을 `sending`으로 바꾸고 커밋
  2. 성공하면 `sent`, `sent_at` 기록
  3. SMTP 예외가 나면 `failed`, `attempts += 1`, `last_error` 기록. 다음 실행에서 `attempts < MAIL_MAX_ATTEMPTS` 이면 재시도
- 실행 도중 프로세스가 죽어 `sending`으로 남은 행은 실제 발송 여부를 알 수 없으므로 **자동 재발송하지 않고** 로그로 경고만 남깁니다. 중복 발송을 피하는 쪽을 택한 결정입니다.
- cron 실행이 겹치지 않도록 작업마다 파일 잠금(`fcntl.flock`)을 사용합니다.

## 결정 3. 메일 발송 방식

- `MAIL_MODE=console`(기본값): 메일 내용을 표준 출력에 찍기만 하고 실제로 보내지 않습니다.
- `MAIL_MODE=smtp`: 환경변수의 SMTP 설정으로 `smtplib`를 통해 보냅니다.
- 설정 항목은 `.env.example`을 참고합니다.
