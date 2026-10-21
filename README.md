# Berlin Housing Alert

베를린 임대주택 매물을 찾아보고, 원하는 조건에 맞는 새 매물이 나오면 알려주는 서비스입니다.

**현재 MVP는 WBM의 WBS 매물 수집 및 이메일 알림에 집중합니다.**

## 사용 방법 (Mac 터미널)

모든 명령은 프로젝트 폴더에서 실행합니다.

### 처음 한 번 설정

```bash
cd ~/Desktop/p/berlin-housing-alert
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

`.env` 의 기본값은 `MAIL_MODE=console` 이라 실제 이메일을 보내지 않습니다.
인증 링크를 직접 열어 보려면 `.env` 에 `MAIL_CONSOLE_OUTBOX=data/outbox` 를 넣으세요.
메일 전체 내용이 `data/outbox/` 폴더에 파일로 저장됩니다 (Git 제외).

새 터미널을 열 때마다 먼저 실행합니다.

```bash
source .venv/bin/activate
```

### 웹사이트 실행

```bash
flask --app web.app run
```

브라우저에서 http://localhost:5000 을 엽니다. "알림 신청"에서 이메일과 조건을 입력한 뒤,
`data/outbox/` 의 메일 파일에 있는 인증 링크를 열어 신청을 확인합니다.

### WBM 매물 가져오기

이 프로그램은 WBM 사이트에 접속하지 않습니다. WBM 이용 조건상 자동 조회는 허용되지 않으므로,
직접 본 목록 페이지를 저장해서 가져옵니다.

1. Chrome 에서 https://www.wbm.de/wohnungen-berlin/angebote/ 를 열고 매물이 모두 보일 때까지 기다립니다.
2. `Cmd+S` → 형식 "웹페이지, HTML만" 으로 저장합니다 (Safari 의 "웹 아카이브" 형식은 읽을 수 없습니다).
3. 먼저 DB 를 바꾸지 않고 파싱 결과를 확인합니다.

```bash
python -m jobs.import_wbm --dry-run ~/Downloads/파일이름.html
```

4. 결과가 맞으면 가져옵니다. 가져온 뒤 조건에 맞는 새 WBS 매물을 알림으로 보냅니다 (console 모드).

```bash
python -m jobs.import_wbm ~/Downloads/파일이름.html
```

- 저장한 페이지는 항상 **부분 목록**으로 취급합니다. 파일에 없는 기존 매물은 마감 처리하지 않습니다.
- WBS 필요 여부가 명확하지 않은 매물은 가져오지 않고 건너뛴 건수와 이유를 출력합니다.
- 처음 가져올 때의 매물은 기준으로 삼아 알림을 보내지 않습니다. 다음 가져오기부터 새로 나타난 매물만 알립니다.
- 종료 코드: `0` 정상, `2` 일부 매물에 필수 값 오류, `3` 페이지 구조를 인식하지 못함 (DB 변경 없음).
  구조를 인식하지 못하면 WBM 페이지 구조가 바뀌었을 수 있으니 `--dry-run` 결과를 확인하세요.

### 기타 명령

```bash
python -m pytest
```

```bash
python -m jobs.notify
```

```bash
python -m jobs.cleanup
```

- `pytest`: 전체 테스트. 테스트는 임시 DB만 사용합니다.
- `jobs.notify`: 대기 중이거나 재시도할 알림만 다시 처리합니다.
- `jobs.cleanup`: 인증하지 않은 오래된 구독 신청을 삭제합니다.

설계와 정책은 [docs/design.md](docs/design.md) 를 참고하세요.

## 개발 방향

1. **MVP:** WBM WBS 매물 수집, 관심 지역 필터, 이메일 알림
2. **확장:** Gewobag, GESOBAU, degewo 등의 WBS 매물 통합
3. **장기:** 일반 임대 매물까지 검색 및 알림 확대

## 기술 스택

| 구분 | 기술 |
| --- | --- |
| 언어 | Python |
| 웹 백엔드 | Flask |
| 프론트엔드 | HTML, CSS, JavaScript |
| 데이터베이스 | SQLite (MVP), PostgreSQL (운영 확장 시 검토) |
| 매물 수집 | Python 기반 사이트별 수집기 |
| 알림 | 이메일 |
| 개발 도구 | Claude Code, Git, GitHub (Private) |

## 기본 구조

```text
부동산 사이트 (WBM → 추후 추가)
             ↓
        사이트별 수집기
             ↓
         매물 데이터베이스
             ↓
      ┌──────┴──────┐
      ↓             ↓
  Flask 웹사이트   알림 작업
      └──────┬──────┘
             ↓
           사용자
```

수집기, 웹사이트, 알림 로직은 가능하면 분리합니다. 단, MVP 단계에서는 불필요한 구조나 프레임워크를 추가하지 않습니다.

## 현재 상태

- 기존 WBM 수집 및 Flask 프로토타입이 있음
- 새 GitHub 프로젝트에 기존 코드를 검토·이관할 예정
- 실시간 수집 정확도, 신규/마감 매물 추적, 이메일 발송 및 배포는 검증이 필요함

## 개발 우선순위

1. 기존 프로토타입을 GitHub 프로젝트에 안전하게 이관
2. WBM WBS 매물 수집 정확도 검증
3. 주기적 수집 및 신규·변경·마감 매물 처리
4. 관심 지역 필터와 이메일 구독·알림 테스트
5. 서버 배포 및 안정적인 자동 실행

## 개발 방식

- **Claude Code**로 로컬 프로젝트의 코드를 작성·수정·테스트합니다.
- **GitHub Private 저장소**에서 변경 이력을 관리합니다.
- 기능을 작게 나누어 구현하고, 테스트한 뒤 커밋합니다.
- 기존에 작동하는 코드는 먼저 검토하고 재사용합니다.
- 구현하지 않은 기능을 완료된 것처럼 표시하지 않습니다.

## 기본 원칙

- 수집 대상 사이트의 robots.txt, 이용 약관 및 접근 정책을 확인하고 준수합니다.
- `.env`, 인증 정보, 사용자 이메일, 로컬 데이터베이스는 Git에 올리지 않습니다.
- 매물 신청은 원본 부동산 사이트에서 진행합니다.

> 비공개 저장소에서 개발 중인 MVP 프로젝트입니다.
