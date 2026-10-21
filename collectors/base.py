"""모든 수집기가 따르는 공통 계약.

수집기는 `name` 속성과 `collect() -> CollectionResult` 메서드만 구현한다.
수집 실패는 예외로 알리고, 목록 전체를 확인했다고 보장할 수 있을 때만
`complete=True` 를 반환한다. (페이지 누락, 결과 0건의 진위 확인 등은 수집기 책임)
"""

from dataclasses import dataclass, field
from typing import Protocol

# 베를린 WBS 소득 등급
WBS_CATEGORIES = ("100", "140", "160", "180", "220")


class CollectionError(Exception):
    """수집기가 정상 수집을 보장할 수 없을 때 발생시킨다."""


@dataclass(frozen=True)
class Listing:
    source: str
    external_id: str
    url: str
    title: str
    is_wbs: bool
    wbs_categories: tuple[str, ...] = ()
    address: str | None = None
    postal_code: str | None = None
    district_raw: str | None = None
    rent_warm: float | None = None
    rent_cold: float | None = None
    size_m2: float | None = None
    rooms: float | None = None


@dataclass(frozen=True)
class CollectionResult:
    """수집 결과.

    complete 는 기본값이 False 다. 수집기는 모든 페이지(추가 로딩 포함)를 확인했다는
    명확한 근거가 있을 때만 True 로 설정한다. 특히 매물 0건은 공급처가 "매물 없음"을
    명시적으로 표시한 경우에만 True 로 보고해야 한다. 그렇지 않으면 기존 매물이 모두
    누락으로 집계되어 잘못 마감될 수 있다.

    partial=True 는 "여기 있는 매물은 확인됐지만, 없는 매물에 대해서는 아무것도 알 수 없다"는 뜻이다.
    (예: 사용자가 직접 저장한 페이지) 이때는 complete 검사를 하지 않고, 저장 시 누락 집계와
    마감을 하지 않는다. complete 와 partial 을 함께 True 로 할 수는 없다.
    """

    listings: list[Listing] = field(default_factory=list)
    complete: bool = False
    partial: bool = False


class Collector(Protocol):
    name: str

    def collect(self) -> CollectionResult: ...


def validate_result(result, source):
    """수집 결과가 정상 수집으로 인정될 수 있는지 검사하고 오류 목록을 반환한다.

    하나라도 오류가 있으면 수집 전체를 실패로 처리해야 한다.
    일부 매물만 버리면 그 매물이 누락으로 집계되어 잘못 마감될 수 있기 때문이다.
    """
    errors = []
    if result.complete and result.partial:
        errors.append("complete 와 partial 을 함께 True 로 할 수 없습니다")
    elif not result.complete and not result.partial:
        errors.append("수집기가 전체 목록 확인을 보장하지 않았습니다 (complete=False)")

    seen = set()
    for index, listing in enumerate(result.listings):
        label = f"매물 #{index} ({listing.external_id or '?'})"
        if listing.source != source:
            errors.append(f"{label}: source 불일치 {listing.source!r} != {source!r}")
        for name in ("external_id", "url", "title"):
            if not (getattr(listing, name) or "").strip():
                errors.append(f"{label}: 필수 필드 {name} 가 비어 있습니다")
        if listing.url and not listing.url.startswith(("https://", "http://")):
            errors.append(f"{label}: url 이 절대 주소가 아닙니다")
        if listing.external_id in seen:
            errors.append(f"{label}: external_id 중복")
        seen.add(listing.external_id)
        for name in ("rent_warm", "rent_cold", "size_m2", "rooms"):
            value = getattr(listing, name)
            if value is not None and value <= 0:
                errors.append(f"{label}: {name} 는 0보다 커야 합니다 ({value})")
        unknown = set(listing.wbs_categories) - set(WBS_CATEGORIES)
        if unknown:
            errors.append(f"{label}: 알 수 없는 WBS 등급 {sorted(unknown)}")
        if listing.wbs_categories and not listing.is_wbs:
            errors.append(f"{label}: WBS 등급이 있는데 is_wbs=False 입니다")
    return errors
