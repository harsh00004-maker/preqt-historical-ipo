"""Rate-limited, retry-capable HTTP client with persistent session reuse."""
from __future__ import annotations

import logging
import time
from typing import Optional

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

log = logging.getLogger(__name__)


class RetryableHttpError(RuntimeError):
    """Raised on transient HTTP status codes (429, 5xx) to trigger retry."""

    def __init__(self, status_code: int, url: str):
        super().__init__(f"HTTP {status_code} from {url}")
        self.status_code = status_code
        self.url = url


class RateLimitedClient:
    """httpx client with per-host throttling, session cookies, and automatic retries."""

    def __init__(
        self,
        user_agent: str,
        timeout: int = 30,
        min_interval: float = 2.5,
        max_retries: int = 3,
    ):
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout,
            follow_redirects=True,
        )
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._last_call_per_host: dict[str, float] = {}

    def _throttle(self, url: str) -> None:
        host = httpx.URL(url).host
        last = self._last_call_per_host.get(host, 0.0)
        wait = self._min_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        self._last_call_per_host[host] = time.monotonic()

    def _request_with_retry(self, method: str, url: str, **kw) -> httpx.Response:
        @retry(
            retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException, RetryableHttpError)),
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1.5, min=2.0, max=20.0),
            reraise=True,
        )
        def _do() -> httpx.Response:
            self._throttle(url)
            log.debug("%s %s", method, url)
            resp = self._client.request(method, url, **kw)
            if resp.status_code in (429, 500, 502, 503, 504):
                log.warning("Transient HTTP %s for %s; retrying", resp.status_code, url)
                raise RetryableHttpError(resp.status_code, url)
            return resp

        return _do()

    def get(self, url: str, **kw) -> httpx.Response:
        return self._request_with_retry("GET", url, **kw)

    def post(self, url: str, **kw) -> httpx.Response:
        return self._request_with_retry("POST", url, **kw)

    def warm_session(self, url: str, headers: Optional[dict] = None) -> None:
        """Visit a landing page (e.g. NSE/BSE home) to establish session cookies."""
        try:
            self._throttle(url)
            self._client.get(url, headers=headers or {})
        except Exception as exc:  # noqa: BLE001
            log.debug("Session warm-up failed for %s: %s", url, exc)

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
