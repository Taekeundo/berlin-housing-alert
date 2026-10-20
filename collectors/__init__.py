"""사용 가능한 수집기 목록. 새 공급처는 여기에 등록한다."""

from collectors.synthetic import SyntheticCollector

COLLECTORS = {
    SyntheticCollector.name: SyntheticCollector,
}


def get_collector(name):
    try:
        return COLLECTORS[name]()
    except KeyError:
        raise ValueError(f"알 수 없는 수집기: {name!r} (사용 가능: {', '.join(COLLECTORS)})") from None
