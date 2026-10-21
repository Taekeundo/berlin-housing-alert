# MVP 설계 메모

README의 Phase 1 MVP를 구현하기 위한 설계 결정을 기록합니다.
구현이 진행되면서 확인된 사실에 따라 갱신합니다.

## 구성 요소

| 위치 | 역할 | 의존 |
| --- | --- | --- |
| `collectors/` | 공급처별 수집기. `name` 과 `collect() -> CollectionResult` 만 구현. 주기 실행용은 `collectors/__init__.py` 에 등록 (`wbm` 은 파일 경로가 필요해 `jobs/import_wbm.py` 에서 직접 사용) | 공급처 |
| `storage.py` | SQLite 스키마와 저장·조회 함수 | sqlite3 |
| `districts.py` | 원본 지역명 → 베를린 12개 Bezirk 정규화 | – |
| `jobs/collect.py` | 수집기 실행 → 정상 수집 검증 → DB 반영 | collectors, storage |
| `jobs/notify.py` | 신규 매물 × 구독 조건 매칭 → 발송·재시도 | storage, subscriptions, mailer |
| `jobs/cleanup.py` | 미인증 구독 신청 정리 | subscriptions |
| `subscriptions.py` | 구독 신청·인증·해지 | storage, mailer |
| `mailer.py` | `console`(기본) / `smtp` 발송 | config |
| `web/` | Flask: 매물 목록, 지역 필터, 구독·해지 | storage |

웹은 수집기를 import하지 않습니다. 둘은 DB로만 연결됩니다.
주기 실행은 cron에서 `python -m jobs.collect && python -m jobs.notify` 로 합니다.

## 데이터 모델

### listings

| 컬럼 | 설명 |
| --- | --- |
| `source`, `external_id` | 출처 사이트와 사이트 내 ID. 함께 UNIQUE |
| `title`, `address`, `url` | 원본 정보. 신청은 `url`(원본 사이트)에서 진행 |
| `district_raw` | 원본 사이트에 표기된 지역명 그대로 |
| `district` | 정규화된 베를린 Bezirk. 매핑 실패 시 NULL |
| `postal_code` | 우편번호 |
| `rent_warm`, `rent_cold`, `size_m2`, `rooms` | 숫자 값. 없으면 NULL. `rooms` 는 2.5 같은 값 허용 |
| `is_wbs` | WBS 필요 여부 (0/1) |
| `wbs_categories` | 오름차순 쉼표 구분 등급 (예: `160,180,220`). 등급 표기가 없으면 빈 문자열 |
| `first_seen`, `last_seen` | 처음·마지막으로 확인된 정상 수집이 **성공한 뒤 DB 에 반영되기 직전** 시각 (UTC ISO 8601). 매물이 DB·목록 화면·알림에 보이기 시작한 시각에 해당하며, 수집 시작 시각은 `collection_runs.started_at` 에 따로 남습니다 |
| `first_seen_run_id` | 처음 확인된 수집 실행. 알림 대상(신규 매물) 판별에 사용 |
| `missed_runs` | 연속된 정상 수집에서 누락된 횟수 |
| `is_active`, `closed_at` | 마감 여부와 마감 처리 시각 |

### collection_runs

수집 실행마다 한 행을 남깁니다: `source`, `started_at`, `finished_at`, `status`(`success`/`failed`), `listing_count`, `error`.

### subscribers

개인정보는 이메일과 알림 조건, 처리에 필요한 시각만 저장합니다.

| 컬럼 | 설명 |
| --- | --- |
| `email` | 소문자로 정규화, UNIQUE |
| `districts`, `wbs_categories` | 쉼표 구분. 빈 값은 전체. `unknown` 은 지역 미확인·등급 미표기 |
| `status` | `pending`(인증 대기) / `active`(구독 중). 해지하면 행을 삭제 |
| `confirm_token_hash`, `confirm_expires_at` | 인증 토큰의 SHA-256 해시와 만료 시각. 원문은 저장하지 않음. 인증 시 삭제 |
| `last_email_sent_at` | 같은 주소로 10분 안에 메일을 다시 보내지 않기 위한 기록 |
| `unsubscribe_salt` | 해지 링크용 HMAC 재료. 해지 토큰 원문은 저장하지 않음 |

구독 흐름 (`subscriptions.py`)

- 신청: 같은 주소의 기존 상태와 상관없이 같은 응답(확인 메일 안내)을 보여 가입 여부가 드러나지 않게 합니다.
  - 새 주소: `pending` 저장, 인증 메일 발송 (메일 발송 실패 시 저장도 취소)
  - 인증 대기 주소: 조건 갱신, 재발송 간격(10분)이 지났으면 새 토큰 발송 (이전 링크 무효)
  - 구독 중 주소: 조건은 바꾸지 않고 "이미 구독 중" 안내와 해지 링크만 발송 (조건 변경은 해지 후 재신청)
- 인증: 링크(GET)는 확인 화면만 보여주고, 버튼(POST)을 눌러야 확정합니다. 메일 보안 스캐너가 링크를 미리 열어도 인증되지 않습니다.
  만료(`CONFIRM_TOKEN_TTL_HOURS`, 기본 24시간)·사용된 토큰은 거부합니다.
- 해지: `HMAC(SECRET_KEY, 구독자 ID + salt)` 로 만든 링크. 확인 화면 후 POST 로 행을 삭제합니다.
  `SECRET_KEY` 를 바꾸면 기존 해지 링크는 무효가 됩니다.
- 정리: `python -m jobs.cleanup` 이 마지막 인증 메일 후 `UNCONFIRMED_RETENTION_DAYS`(기본 7일)가 지난 미인증 신청을 삭제합니다.
- 응답 헤더: 모든 페이지 `Referrer-Policy: no-referrer`, 인증·해지 페이지 `Cache-Control: no-store`.

### notifications

`(subscriber_id, listing_id)` UNIQUE. 구독자를 삭제(해지)하면 함께 삭제됩니다(`ON DELETE CASCADE`).

| status | 의미 | 재발송 |
| --- | --- | --- |
| `pending` | 발송 대기 | 다음 발송 대상 |
| `sending` | 발송 직전 표시 | 다음 실행 시작 때 `unknown` 으로 변경 |
| `sent` | SMTP 서버가 수락함 (실제 발송) | 없음 |
| `console` | console 모드에서 출력만 함. **실제 발송 아님** | 없음 |
| `failed` | 발송 실패 | `attempts < MAIL_MAX_ATTEMPTS` 이면 재시도 |
| `gave_up` | 최대 시도 횟수 도달 | 없음 |
| `unknown` | 발송 도중 중단되어 성공 여부 불명 | 없음 (중복 위험) |
| `skipped` | 발송 전에 매물이 마감됨 | 없음 |

## 결정 1. 수집 실패를 마감으로 판단하지 않는다

- 수집 실행은 다음을 모두 만족할 때만 **정상 수집**으로 기록합니다.
  - 수집기가 예외 없이 끝남 (`CollectionError` 든 다른 예외든 모두 실패)
  - 수집기가 `complete=True` 로 전체 목록 확인을 보장함
  - `collectors.base.validate_result` 검증을 통과함 (아래 "데이터 공급처 연결 요건")
- 매물 하나라도 검증에 실패하면 수집 전체를 실패로 처리합니다. 그 매물만 버리면 누락으로 집계되어 잘못 마감될 수 있기 때문입니다.
- 실패한 수집은 `collection_runs`에 `failed`로 남기고, `listings`는 **전혀 건드리지 않습니다**.
- 정상 수집일 때만:
  - 보인 매물: `last_seen` 갱신, `missed_runs = 0`. 마감 상태였다면 다시 활성화
  - 안 보인 활성 매물: `missed_runs += 1`
  - `missed_runs >= CLOSE_AFTER_MISSED_RUNS`(기본 2)이면 `is_active = 0`, `closed_at` 기록
- 신규 매물 = 정상 수집에서 처음 등장한 `(source, external_id)`.

## 결정 2. 알림 대상, 재시도, 중복 방지 (`jobs/notify.py`)

- **대상 매물:** 활성 구독자의 지역·WBS 등급 조건에 맞는 활성 WBS 매물 중 다음을 모두 만족하는 것
  - 구독 인증 시각 이후 처음 확인된 매물: `first_seen >= confirmed_at`, **같은 초 포함**.
    `first_seen` 은 수집이 성공한 뒤 DB 에 반영하기 직전 시각이므로, 긴 수집 도중 인증한 사용자도 그 수집에서 새로 발견된 매물을 받고,
    수집 반영 이후 인증한 사용자는 이미 목록 화면에 있던 매물을 받지 않습니다.
    모든 시각은 초 단위 UTC ISO 문자열(`+00:00`)로 저장해 문자열 비교로 순서를 판단합니다.
  - 공급처의 **첫 정상 수집(기준 수집)** 에서 확인된 매물이 아님.
    처음 DB를 채우거나 새 공급처를 연결했을 때 기존 매물이 한꺼번에 "신규"로 발송되는 것을 막습니다.
- **등급 매칭:** 목록 화면과 같은 `storage.listing_filter` 를 씁니다. 등급 표기가 없는 매물은 특정 등급으로 매칭하지 않고,
  구독자가 "등급 미표기"를 고르거나 등급을 하나도 고르지 않은 경우에만 포함됩니다.
- **중복 방지:** `INSERT OR IGNORE` 와 UNIQUE 제약으로 같은 매물이 같은 구독자에게 두 번 큐에 들어가지 않습니다.
- **발송:** 구독자별로 `pending` 과 재시도 가능한 `failed` 를 메일 한 통으로 묶습니다.
  1. 메일 내용을 먼저 만듭니다. 실패하면 발송 전이므로 `failed`(`last_error` 가 `발송 전 오류:` 로 시작)
  2. 해당 행을 `sending` 으로 바꾸고 커밋한 직후 발송
  3. 성공하면 `sent`(SMTP) 또는 `console`(console 모드), `sent_at` 기록
  4. 예외가 나면 `attempts += 1`, `last_error`(`발송 오류:`) 기록, 최대 횟수에 도달하면 `gave_up`, 아니면 `failed`
  - SMTP 서버가 메시지를 받은 뒤 연결 종료(QUIT)에서 난 오류는 성공으로 봅니다 (재발송하면 중복).
  - 한 구독자의 실패는 다른 구독자 발송을 막지 않습니다.
- **종료 코드와 로그 (`python -m jobs.notify`):** `0` 정상(실행 중복으로 건너뜀 포함), `1` 예기치 않은 오류,
  `2` 일부 실패·재시도 예정(WARNING), `3` 이번 실행에서 `gave_up`·`unknown` 발생(ERROR, 운영자 확인 필요).
  누적 미해결 `gave_up`·`unknown` 건수는 매 실행 WARNING 으로 남깁니다. 로그에는 이메일 주소 대신 구독자 ID만 남깁니다.
- **중단 처리:** 다음 실행 시작 때 남아 있는 `sending` 은 `unknown` 으로 바꾸고 자동 재발송하지 않습니다.
  알림이 빠질 수 있지만 중복 발송을 피하는 쪽을 택했습니다. 실행 결과에 경고를 출력합니다.
- **해지:** 모든 알림 메일 본문과 `List-Unsubscribe` 헤더에 해지 링크를 넣습니다. 해지하면 구독자와 알림 행이 삭제됩니다.
- **동시 실행 방지:** 작업마다 파일 잠금(`jobs/lock.py`)을 사용합니다.
- **테스트 매물:** 합성 데이터나 예시 도메인 매물은 화면과 메일에 "테스트 매물"로 표시하고 원본 링크를 넣지 않습니다.

## 결정 3. 메일 발송 방식과 로그 정책

- `MAIL_MODE=console`(기본값): 실제로 보내지 않습니다. 표준 출력에는 받는 주소(`p***@example.org`)와
  URL 의 `token`·`t` 값을 가린 요약만 남깁니다. 표준 출력은 cron·systemd 를 통해 운영 로그로 흘러갈 수 있기 때문입니다.
- `MAIL_CONSOLE_OUTBOX`: 개발 PC에서 링크를 열어 봐야 할 때만 지정합니다. 전체 메일은 이 폴더의 파일에만 저장됩니다
  (`data/outbox` 는 Git 제외). 운영 서버에서는 비워 둡니다.
- `MAIL_MODE=smtp`: 환경변수의 SMTP 설정으로 보내며 메일 내용을 기록하지 않습니다.
- 웹 앱의 메일 발송 실패 로그에는 예외 종류만 남깁니다 (예외 메시지에 주소가 들어갈 수 있음).
- 남은 위험: 인증·해지 링크는 URL 쿼리에 토큰이 있어 웹 서버 접속 로그(개발 서버, 리버스 프록시)에 남을 수 있습니다.
  운영에서는 접속 로그의 쿼리 문자열을 가리거나 보관 기간을 짧게 해야 합니다.

## 구독 신청 요청 제한

- `POST /subscribe` 만 IP 당 `SUBSCRIBE_RATE_WINDOW_MINUTES`(기본 10분) 동안 `SUBSCRIBE_RATE_LIMIT`(기본 5회)로 제한하고,
  넘으면 `429` 와 `Retry-After` 를 돌려줍니다. 같은 주소로의 메일 재발송 제한(10분)과는 별개입니다.
- 웹 프로세스 메모리에 기록하는 단일 서버용 구현입니다. 재시작하면 초기화되고 워커마다 따로 셉니다.
- 클라이언트 IP 는 기본적으로 접속 주소(`REMOTE_ADDR`)만 씁니다. `X-Forwarded-For` 는 `TRUSTED_PROXY_COUNT` 를
  1 이상으로 설정했을 때만, 그 수만큼의 프록시 값만 믿습니다 (`werkzeug` `ProxyFix`).

## 데이터 공급처 연결 요건

새 공급처(사이트 수집기, 공식 피드, 제휴 API 등)는 `collectors/` 에 수집기 하나를 추가하고
`COLLECTORS` 에 등록하면 됩니다. 수집기는 다음을 지켜야 합니다.

### 필드

| 필드 | 필수 | 조건 |
| --- | --- | --- |
| `external_id` | ✓ | 공급처 안에서 안정적인 고유 ID. 제목에서 만든 URL slug처럼 바뀔 수 있는 값은 쓰지 않음 |
| `url` | ✓ | 원본 매물 페이지의 절대 주소 (`http(s)://`) |
| `title` | ✓ | 원본 제목 |
| `is_wbs` | ✓ | 공급처가 명시한 WBS 필요 여부. 추정하지 않음 |
| `wbs_categories` | | `100/140/160/180/220` 중 해당 등급. 표기가 없으면 빈 값 (`collectors.wbs.extract_wbs_categories` 사용 가능) |
| `district_raw` | | 공급처 표기 그대로. 정규화는 저장 시 `districts.py` 가 수행 |
| `address`, `postal_code` | | 원본 표기 |
| `rent_warm`, `rent_cold`, `size_m2`, `rooms` | | 0보다 큰 숫자로 변환된 값. 없으면 `None` |

### 정상 수집 조건 (수집기 책임)

- 페이지네이션·추가 로딩이 있으면 모든 페이지를 확인한 경우에만 `complete=True`
- 결과 0건은 공급처가 "매물 없음"을 명시적으로 표시한 경우에만 `complete=True`
- 응답 오류, 구조 변경(목록 영역 없음), 파싱 실패는 `CollectionError` 로 알림
- 공급처의 이용 조건이 허용하는 방식과 주기로만 접근

### 정상 수집 조건 (공통 검증, `validate_result`)

- 필수 필드가 비어 있지 않음, `url` 이 절대 주소, `external_id` 중복 없음
- `source` 가 수집기 이름과 같음
- 숫자 필드는 0보다 큼, WBS 등급은 알려진 값만, 등급이 있으면 `is_wbs=True`

## WBM 연동: 직접 저장한 페이지 가져오기 (`collectors/wbm.py`, `jobs/import_wbm.py`)

WBM 공개 API·피드·공식 이메일 알림은 확인되지 않았고, Impressum 이 자동 조회를 금지하므로
사이트에 접속하는 수집기는 만들지 않습니다. 사용자가 공식 검색 화면을 보고 브라우저로 저장한
목록 HTML 만 내 PC에서 읽습니다. (이 방식이 이용 조건상 허용되는지는 법적으로 확인되지 않았습니다.)

- **부분 목록:** 저장한 파일은 전체 목록이라는 보장이 없으므로 `CollectionResult(partial=True)` 로 반환합니다.
  공통 검증은 `complete` 검사만 건너뛰고, 저장할 때 `mark_missing=False` 로 누락 집계·마감을 하지 않습니다.
  따라서 WBM 매물은 현재 자동으로 마감되지 않습니다. 전체 목록 모드는 구현하지 않았습니다.
- **수집 기록:** 가져오기도 `collection_runs` 에 `success`/`failed` 로 남습니다 (스키마 변경 없음).
  첫 정상 가져오기는 기준 수집이 되어 알림을 보내지 않습니다.
- **WBS 판별 (추측 금지):**
  - 필요: 특징 목록에 `WBS`, 또는 제목에 등급("WBS 140")이나 부정 표현이 아닌 "WBS"
  - 불필요: "ohne WBS", "kein WBS", "WBS nicht erforderlich" 같은 명시적 표현
  - 둘 다 없거나 서로 모순되면 **가져오지 않고 건너뜀** (건수·이유 출력). `is_wbs` 는 NOT NULL 이라 미확인을 저장할 수 없기 때문
  - 등급은 제목에서만 추출. 없으면 "등급 미표기"
- **필드:** ID(`data-id`), 제목, 주소, 우편번호(주소의 10000~14999), 원본 지역명(`.area`) → Bezirk 정규화,
  관리비 포함 임대료, 면적, 방 수, 원본 URL(`https://www.wbm.de` 기준 절대 주소).
  관리비 제외 임대료는 목록 페이지에 없어 항상 NULL(미확인). 읽지 못한 숫자도 NULL.
- **오류 구분:**
  - WBS 불명확·같은 매물 중복: 건너뜀 (정상 종료)
  - 개별 매물의 필수 값(ID, 제목, URL) 없음: 그 매물만 건너뛰고 오류로 보고 (종료 코드 2)
  - 목록 페이지로 인식할 수 없거나 모든 매물의 필수 값을 읽지 못함: 구조 변경으로 보고 전체 실패 (종료 코드 3, DB 변경 없음)
- **검증 상태:** 선택자는 직접 만든 테스트용 HTML(`tests/fixtures/wbm/`) 기준이며 실제 WBM HTML 로는 아직 검증하지 않았습니다.
  `python -m jobs.import_wbm --dry-run 파일.html` 로 DB 변경 없이 확인합니다. 실제 HTML 은 저장소에 넣지 않습니다.

## 데이터 이용 방식별 위험과 선택지

최종 판단은 프로젝트 오너가 합니다. 아래는 2026-10-20 조사 기준입니다.

- **확인된 사실:** WBM, degewo, GESOBAU, STADT UND LAND 의 법적 고지와 inberlinwohnen.de 이용 약관에
  자동 조회, 외부 데이터베이스 구축, 상업적 이용을 제한하는 조항이 있습니다. robots.txt 는 WBM 매물 페이지를 막지 않습니다.
  공개된 API, RSS, 데이터 피드는 확인하지 못했습니다. 여러 경쟁사가 이 회사들의 매물로 유료 모니터링 서비스를 운영 중입니다
  (허가 여부는 공개 자료로 확인되지 않음).
- **법적으로 불확실한 부분:** 사이트에 게시한 이용 조건이 방문자에게 계약상 효력이 있는지,
  데이터베이스 제작자 권리(§87b UrhG) 침해에 해당하는지, 실제로 어떤 조치(경고장, 금지 청구, 차단)가 따를 수 있는지는
  사실관계와 해석에 따라 달라지며, 독일 법률 전문가의 검토 없이 확정할 수 없습니다.

| 방식 | 주요 위험 | 비용·난이도 | 비고 |
| --- | --- | --- | --- |
| 서면 허가 후 사이트 수집 | 허가 범위 제한, 협상 시간 | 낮음 | 회사별 개별 문의 |
| BBU(inberlinwohnen.de) 피드·제휴 | 존재 여부·조건 미확인, 라이선스 비용 가능 | 중간 | 성사 시 7개사 일괄 |
| 허가 없이 공개 페이지 수집 | 이용 조건 위반 주장, 법적 조치·차단 가능성 (법적 결론은 불확실) | 낮음 | 경쟁사들이 운영 중인 방식으로 보이나 근거 미확인 |
| 법률 검토 후 결정 | 상담 비용 | – | 위 방식들의 위험 크기 판단에 필요 |

현재 상태: 실제 사이트 수집기는 구현·실행하지 않았고, 합성 데이터 수집기(`synthetic`)만 있습니다.
