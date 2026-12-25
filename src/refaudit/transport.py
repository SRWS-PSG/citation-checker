"""Shared request retries and per-reference lookup outcomes."""

import time
from email.utils import parsedate_to_datetime
from threading import Lock

import requests

from .budget import TimeBudget


class LookupLog:
    """Record final outcomes across parallel sources for one reference."""

    def __init__(self) -> None:
        self._lock = Lock()
        self.failed: dict[str, str] = {}
        self.answered: set[str] = set()

    def reset(self) -> None:
        with self._lock:
            self.failed.clear()
            self.answered.clear()

    def answer(self, source: str) -> None:
        with self._lock:
            self.answered.add(source)

    def fail(self, source: str, reason: str) -> None:
        with self._lock:
            self.failed.setdefault(source, reason)

    def can_cache(self, source: str, blockers: set[str] | None = None) -> bool:
        with self._lock:
            return source in self.answered and self.failed.keys().isdisjoint(blockers or {source})


def decode_json(response: requests.Response, log: LookupLog, source: str | None):
    try:
        return response.json()
    except ValueError as exc:
        if source is not None:
            log.fail(source, type(exc).__name__)
        return None


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        return float(value)
    except ValueError:
        try:
            return parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 0


def get(
    session: requests.Session,
    url: str,
    budget: TimeBudget,
    log: LookupLog,
    source: str,
    *,
    ignore_budget: bool = False,
    **kwargs,
) -> requests.Response:
    """Retry transient errors within the budget, raising the final HTTP error."""
    if source in log.failed:
        raise requests.ConnectionError(log.failed[source])
    attempt = 1
    while True:
        wait = 2 ** (attempt - 1)
        try:
            timeout = 10.0 if ignore_budget and attempt == 1 else budget.http_timeout()
            response = session.get(url, timeout=timeout, **kwargs)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
            if attempt >= 2 or wait > budget.remaining - 1:
                log.fail(source, type(exc).__name__)
                raise
        except requests.RequestException as exc:
            log.fail(source, type(exc).__name__)
            raise
        else:
            status = response.status_code
            transient = status == 429 or 500 <= status < 600
            if transient:
                wait = max(wait, _retry_after(response.headers.get("Retry-After")))
            if not transient or attempt >= 5 or wait > 60 or wait > budget.remaining - 1:
                if 200 <= status < 300 or (
                    source != "crossref-updates" and status in {400, 404, 406, 410}
                ):
                    log.answer(source)
                else:
                    log.fail(source, f"HTTP {status}")
                response.raise_for_status()
                return response
        time.sleep(wait)
        attempt += 1
