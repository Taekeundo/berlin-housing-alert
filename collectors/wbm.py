"""WBM 매물 목록: 사용자가 브라우저에서 직접 저장한 HTML 파일을 읽는다.

이 모듈은 WBM 사이트에 접속하지 않는다. 자동 조회는 WBM 이용 조건상 허용되지 않으므로,
사용자가 공식 검색 화면을 보고 저장한 파일만 처리한다.

- 저장한 페이지는 전체 목록이라는 보장이 없으므로 항상 부분 목록(partial)으로 반영한다.
  파일에 없는 기존 매물은 누락으로 세지 않고 마감하지도 않는다.
- WBS 필요 여부가 명확하지 않은 매물은 추측하지 않고 건너뛴다 (건수와 이유를 보고).
- 개별 매물의 필수 값(ID, 제목, 원본 URL) 오류는 그 매물만 건너뛰고 오류로 보고한다.
- 페이지 구조를 인식할 수 없거나 모든 매물에서 필수 값을 읽지 못하면 구조 변경으로 보고
  가져오기 전체를 실패시킨다.

주의: 아래 선택자는 2026-10 조사 때 본 구조를 바탕으로 직접 만든 테스트용 HTML 기준이며,
사용자가 저장한 실제 WBM HTML로는 아직 검증하지 않았다.
`python -m jobs.import_wbm --dry-run 파일.html` 로 DB 변경 없이 파싱 결과를 확인할 수 있다.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from collectors.base import CollectionError, CollectionResult, Listing
from collectors.wbs import analyze_wbs

SOURCE = "wbm"
BASE_URL = "https://www.wbm.de/"

# --- 가정한 HTML 구조 (실제 HTML 미검증) -------------------------------------------
PAGE_MARKERS = ".tx-openimmo, .openimmo-search-form"
ITEM = ".openimmo-search-list-item"
ITEM_ID_ATTR = "data-id"
TITLE = "h2.imageTitle"
ADDRESS = ".address"
AREA = ".area"
RENT = ".main-property-rent"
SIZE = ".main-property-size"
ROOMS = ".main-property-rooms"
FEATURES = ".check-property-list li"
DETAIL_LINK = "a.immo-button-cta[href], a[href*='/angebote/details/']"

_NUMBER = re.compile(r"\d[\d.]*(?:,\d+)?")
_POSTAL_CODE = re.compile(r"\b(1[0-4]\d{3})\b")  # 베를린 우편번호 범위
_WBS_NEGATIVE = re.compile(
    r"\b(?:ohne|kein(?:en)?)\s+WBS\b|\bWBS\s+(?:ist\s+)?nicht\s+(?:erforderlich|notwendig|nötig)",
    re.IGNORECASE,
)
_WBS_WORD = re.compile(r"\bWBS\b", re.IGNORECASE)


@dataclass
class ParseReport:
    listings: list[Listing] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (매물, 이유) WBS 불명확·중복
    errors: list[tuple[str, str]] = field(default_factory=list)  # (매물, 이유) 필수 값 오류
    notes: list[tuple[str, str]] = field(default_factory=list)  # (매물, 내용) 가져왔지만 확인할 점
    items_found: int = 0


def parse_german_number(text):
    """'1.112,13 €' → 1112.13, '71,75 m²' → 71.75, '3' → 3.0. 읽을 수 없으면 None."""
    match = _NUMBER.search(text or "")
    if not match:
        return None
    number = match.group(0)
    if "," in number:
        number = number.replace(".", "").replace(",", ".")
    elif "." in number and len(number.rsplit(".", 1)[1]) != 3:
        pass  # '71.75' 처럼 점이 소수점으로 쓰인 경우
    else:
        number = number.replace(".", "")
    value = float(number)
    return value if value > 0 else None


def classify_wbs(title, features):
    """(is_wbs, 등급, 불명확 이유) 를 반환한다. 명확하지 않으면 is_wbs 는 None."""
    texts = [title or "", *features]
    negative = any(_WBS_NEGATIVE.search(text) for text in texts)
    categories, _ = analyze_wbs(title)
    positive_feature = any(_WBS_WORD.search(f) and not _WBS_NEGATIVE.search(f) for f in features)
    positive_title = bool(categories) or bool(_WBS_WORD.search(_WBS_NEGATIVE.sub("", title or "")))

    if negative and (positive_feature or positive_title):
        return None, (), "WBS 필요/불필요 표시가 서로 모순됨"
    if negative:
        return False, (), None
    if positive_feature or positive_title:
        return True, categories, None
    return None, (), "WBS 필요 여부 표시 없음"


def _text(item, selector):
    element = item.select_one(selector)
    if element is None:
        return None
    text = " ".join(element.get_text(" ", strip=True).split())
    return text or None


def parse_list_html(html, base_url=BASE_URL):
    """저장한 WBM 목록 HTML 을 읽는다. 페이지 구조를 인식할 수 없으면 CollectionError."""
    soup = BeautifulSoup(html, "html.parser")
    items = soup.select(ITEM)
    if not items and soup.select_one(PAGE_MARKERS) is None:
        raise CollectionError("WBM 매물 목록 페이지로 인식할 수 없습니다 (구조 변경 또는 다른 페이지)")

    report = ParseReport(items_found=len(items))
    seen = set()
    for index, item in enumerate(items, 1):
        external_id = (item.get(ITEM_ID_ATTR) or "").strip()
        title = _text(item, TITLE)
        link = item.select_one(DETAIL_LINK)
        url = urljoin(base_url, link["href"].strip()) if link and link.get("href", "").strip() else None
        label = external_id or title or f"{index}번째 매물"

        missing = [name for name, value in (("ID", external_id), ("제목", title), ("원본 URL", url)) if not value]
        if missing:
            report.errors.append((label, f"필수 값 없음: {', '.join(missing)}"))
            continue
        if external_id in seen:
            report.skipped.append((label, "같은 매물 중복"))
            continue
        seen.add(external_id)

        features = [" ".join(li.get_text(" ", strip=True).split()) for li in item.select(FEATURES)]
        is_wbs, categories, unclear = classify_wbs(title, features)
        if is_wbs is None:
            report.skipped.append((label, unclear))
            continue

        _, wbs_note = analyze_wbs(title)
        if is_wbs and wbs_note:
            report.notes.append((label, wbs_note))

        address = _text(item, ADDRESS)
        postal = _POSTAL_CODE.search(address or "")
        report.listings.append(
            Listing(
                source=SOURCE,
                external_id=external_id,
                url=url,
                title=title,
                is_wbs=is_wbs,
                wbs_categories=categories,
                address=address,
                postal_code=postal.group(1) if postal else None,
                district_raw=_text(item, AREA),
                rent_warm=parse_german_number(_text(item, RENT)),
                rent_cold=None,  # 목록 페이지에 없음: 미확인
                size_m2=parse_german_number(_text(item, SIZE)),
                rooms=parse_german_number(_text(item, ROOMS)),
            )
        )

    if items and not report.listings and len(report.errors) == len(items):
        raise CollectionError(
            f"매물 {len(items)}건 모두 필수 값을 읽지 못했습니다 (구조 변경 가능성): {report.errors[0][1]}"
        )
    return report


class WbmSavedPageCollector:
    """사용자가 저장한 WBM 목록 HTML 파일들을 하나의 부분 목록으로 읽는다."""

    name = SOURCE

    def __init__(self, paths):
        self.paths = [Path(p) for p in paths]
        self.report = ParseReport()

    def collect(self):
        combined = ParseReport()
        seen = set()
        for path in self.paths:
            try:
                html = path.read_text(encoding="utf-8", errors="replace")
            except OSError as error:
                raise CollectionError(f"{path.name}: 파일을 읽을 수 없습니다: {error}") from error
            try:
                report = parse_list_html(html)
            except CollectionError as error:
                raise CollectionError(f"{path.name}: {error}") from error
            combined.items_found += report.items_found
            combined.errors += [(f"{path.name}: {label}", reason) for label, reason in report.errors]
            combined.skipped += [(f"{path.name}: {label}", reason) for label, reason in report.skipped]
            combined.notes += [(f"{path.name}: {label}", note) for label, note in report.notes]
            for listing in report.listings:
                if listing.external_id in seen:
                    combined.skipped.append((f"{path.name}: {listing.external_id}", "다른 파일과 같은 매물"))
                    continue
                seen.add(listing.external_id)
                combined.listings.append(listing)
        self.report = combined
        return CollectionResult(listings=combined.listings, partial=True)
