"""매물 텍스트에서 WBS 등급을 추출하는 공용 도우미."""

import re

from collectors.base import WBS_CATEGORIES

# "WBS 160/180/220", "WBS 140 und 160", "WBS-100" 처럼 WBS 뒤에 이어지는 등급 숫자 묶음
_WBS_GROUP = re.compile(r"WBS[\s\-:]*((?:\d{3}(?:\s*(?:/|,|und|oder|&)\s*)?)+)", re.IGNORECASE)
_NUMBER = re.compile(r"\d{3}")


def extract_wbs_categories(text):
    """텍스트에 표기된 WBS 등급을 정렬된 튜플로 반환한다. 알 수 없는 숫자는 무시한다."""
    found = set()
    for group in _WBS_GROUP.findall(text or ""):
        found.update(n for n in _NUMBER.findall(group) if n in WBS_CATEGORIES)
    return tuple(sorted(found, key=int))
