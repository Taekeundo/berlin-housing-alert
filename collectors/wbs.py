"""매물 텍스트에서 WBS 등급을 추출하는 공용 도우미.

베를린 WBS 등급은 소득 상한을 뜻한다 (berlin.de Mietratgeber, 2026-10-22 확인):
100, 140(+40 %), 160(+60 %), 180(+80 %), 220(+120 %). 200 등급은 공식 자료에서 확인되지 않았다.

해석 규칙 (확실한 표기만 등급을 확정하고, 나머지는 '등급 미표기'로 둔다)
- 나열형 "WBS 160/180/220", "WBS 140 und 160", "WBS 100, 140" → 적힌 등급 그대로
- 범위형 "WBS 100-220", "WBS 140–180", "WBS 100 bis 160" → 등급을 확정하지 않음.
  범위 안의 모든 등급이 실제로 신청 가능하다는 공식 근거가 없으므로 펼치지 않는다.
- 지원하지 않는 숫자("WBS 200", "WBS 999")가 섞임 → 등급을 확정하지 않음
- 한쪽 끝만 있는 표기("WBS bis 180", "WBS ab 140") → 등급을 확정하지 않음
- 숫자 뒤에 단위가 붙으면 등급이 아니다: "WBS 160 - 120 m²" → 160
등급을 확정하지 않은 경우에도 WBS 필요 여부 판단(collectors/wbm.py)에는 영향이 없다.
"""

import re

from collectors.base import WBS_CATEGORIES

_WBS = re.compile(r"\bWBS\b", re.IGNORECASE)
_LEAD = re.compile(r"[\s\-:]*")
_NUMBER = re.compile(r"(\d{3})(?!\d)")
_SEPARATOR = re.compile(r"\s*(/|,|&|\bund\b|\boder\b|\bsowie\b|–|—|-|\bbis\b)\s*", re.IGNORECASE)
_RANGE_SEPARATORS = {"-", "–", "—", "bis"}
_UNIT_AFTER = re.compile(r"\s*(?:m²|m2|qm|€|eur\b|euro\b|zimmer|zi\b|%)", re.IGNORECASE)
_ONE_SIDED = re.compile(r"(?:bis|ab|max\.?|mind\.?)\s*\d{3}", re.IGNORECASE)


def _read_expression(text, start):
    """WBS 바로 뒤의 등급 표기를 읽어 [(앞 구분자, 숫자), ...] 와 한쪽 범위 여부를 반환한다."""
    pos = _LEAD.match(text, start).end()
    if _ONE_SIDED.match(text, pos):
        return [], True
    first = _NUMBER.match(text, pos)
    if not first:
        return [], False
    items = [(None, first.group(1), first.end())]
    pos = first.end()
    while True:
        separator = _SEPARATOR.match(text, pos)
        if not separator:
            break
        number = _NUMBER.match(text, separator.end())
        if not number:
            break
        items.append((separator.group(1).lower(), number.group(1), number.end()))
        pos = number.end()
    # 마지막 숫자 뒤에 단위가 붙으면 등급이 아니라 면적·금액 등이다
    while items and _UNIT_AFTER.match(text, items[-1][2]):
        items.pop()
    return [(sep, num) for sep, num, _ in items], False


def analyze_wbs(text):
    """(확정된 등급 튜플, 참고 메시지) 를 반환한다. 확정할 수 없으면 등급은 () 이다."""
    text = text or ""
    found = set()
    notes = []
    for match in _WBS.finditer(text):
        items, one_sided = _read_expression(text, match.end())
        snippet = text[match.start():match.start() + 30].split("\n")[0].strip()
        if one_sided:
            notes.append(f"한쪽 범위 표기 '{snippet}'")
            continue
        if not items:
            continue
        numbers = [num for _, num in items]
        unknown = [num for num in numbers if num not in WBS_CATEGORIES]
        if any(sep in _RANGE_SEPARATORS for sep, _ in items[1:]):
            notes.append(f"범위 표기 '{snippet}'")
        elif unknown:
            notes.append(f"지원하지 않는 등급 {', '.join(unknown)} ('{snippet}')")
        else:
            found.update(numbers)
    if notes:
        return (), "WBS 등급을 확정하지 않음 (등급 미표기로 처리): " + "; ".join(notes)
    return tuple(sorted(found, key=int)), None


def extract_wbs_categories(text):
    """텍스트에 표기된 WBS 등급을 정렬된 튜플로 반환한다. 확정할 수 없으면 ()."""
    return analyze_wbs(text)[0]
