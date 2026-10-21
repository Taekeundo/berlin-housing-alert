"""단일 서버 MVP용 메모리 기반 요청 제한.

웹 프로세스 메모리에만 기록하므로 프로세스를 재시작하면 초기화되고,
워커가 여러 개면 워커마다 따로 센다. 여러 서버로 늘릴 때는 공용 저장소 기반으로 바꿔야 한다.
"""

import threading
import time
from collections import deque

# 오래된 키가 계속 쌓이지 않도록, 키가 이만큼 늘면 만료된 기록을 정리한다
_PRUNE_THRESHOLD = 10_000


class RateLimiter:
    def __init__(self, limit, window_seconds, clock=time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key):
        """요청 한 번을 기록한다. 허용되면 0, 제한되면 다시 시도할 수 있을 때까지의 초를 반환한다."""
        now = self.clock()
        with self._lock:
            if len(self._hits) > _PRUNE_THRESHOLD:
                self._prune(now)
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, int(hits[0] + self.window - now) + 1)
            hits.append(now)
            return 0

    def _prune(self, now):
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= now - self.window]:
            del self._hits[key]
