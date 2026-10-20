"""합성 데이터 수집기. 실제 사이트에 접속하지 않고 JSON 파일에서 매물을 읽는다.

개발과 테스트용이며, JSON 파일을 바꿔 가며 신규·누락·마감 흐름을 재현할 수 있다.
파일 형식: {"complete": true, "listings": [{...Listing 필드...}, ...]}
"""

import json
from pathlib import Path
from urllib.parse import urlparse

from collectors.base import CollectionError, CollectionResult, Listing

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "synthetic_listings.json"

# RFC 2606 예시용 도메인. 실제 매물 페이지가 아니다.
_EXAMPLE_DOMAINS = ("example.org", "example.com", "example.net")


def is_test_listing(source, url):
    """합성 데이터이거나 예시용 도메인을 가리키는 테스트 매물인지 판단한다."""
    host = (urlparse(url or "").hostname or "").lower()
    return source == SyntheticCollector.name or any(
        host == domain or host.endswith("." + domain) for domain in _EXAMPLE_DOMAINS
    )


class SyntheticCollector:
    name = "synthetic"

    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)

    def collect(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CollectionError(f"합성 데이터 파일을 읽을 수 없습니다: {error}") from error

        listings = []
        for item in data.get("listings", []):
            item = dict(item, source=self.name)
            item["wbs_categories"] = tuple(item.get("wbs_categories", ()))
            try:
                listings.append(Listing(**item))
            except TypeError as error:
                raise CollectionError(f"매물 형식 오류: {error}") from error
        return CollectionResult(listings=listings, complete=bool(data.get("complete", False)))
