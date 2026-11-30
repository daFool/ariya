"""Async HTTP client for Fintraffic Digitraffic AFIR REST API."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import httpx

from ariya.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class FetchResult(Generic[T]):
    """Result of an AFIR REST endpoint fetch."""

    not_modified: bool
    data: T | None
    etag: str | None = None


class AfirRestClient:
    """Async REST client sending required gzip and Digitraffic-User headers."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_base_delay: float = 1.0,
    ) -> None:
        self._settings = settings
        self._retry_base_delay = retry_base_delay
        self._etags: dict[str, str] = {}
        self._client = httpx.AsyncClient(
            base_url=settings.api_base_url,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "Digitraffic-User": settings.digitraffic_user,
            },
            timeout=httpx.Timeout(settings.http_timeout_seconds),
            follow_redirects=True,
            transport=transport,
        )

    async def __aenter__(self) -> AfirRestClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    def clear_etag(self, path: str) -> None:
        self._etags.pop(path, None)

    def _retry_delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    return max(0.0, min(float(retry_after), 60.0))
                except ValueError:
                    pass
        return min(self._retry_base_delay * (2**attempt), 30.0)

    async def _get_json(self, path: str, *, use_etag: bool) -> FetchResult[Any]:
        headers: dict[str, str] = {}
        if use_etag and path in self._etags:
            headers["If-None-Match"] = self._etags[path]

        max_retries = self._settings.http_max_retries
        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                response = await self._client.get(path, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= max_retries:
                    raise
                delay = self._retry_delay(attempt)
                logger.warning(
                    "Transient network error on GET %s (attempt %d/%d): %s; retrying in %.1fs",
                    path,
                    attempt + 1,
                    max_retries + 1,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            if response.status_code == 304:
                logger.info("GET %s returned 304 Not Modified (ETag cache hit)", path)
                return FetchResult(not_modified=True, data=None, etag=self._etags.get(path))

            if response.status_code in _RETRYABLE_STATUS_CODES:
                if attempt < max_retries:
                    delay = self._retry_delay(attempt, response)
                    logger.warning(
                        "Retryable HTTP %d on GET %s (attempt %d/%d); retrying in %.1fs",
                        response.status_code,
                        path,
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                response.raise_for_status()

            response.raise_for_status()

            etag = response.headers.get("ETag")
            if use_etag and etag:
                self._etags[path] = etag

            return FetchResult(not_modified=False, data=response.json(), etag=etag)

        assert last_error is not None
        raise last_error

    async def fetch_operators(self, *, use_etag: bool | None = None) -> FetchResult[Any]:
        effective_etag = self._settings.use_etag if use_etag is None else use_etag
        return await self._get_json("/operators", use_etag=effective_etag)

    async def fetch_locations(self, *, use_etag: bool | None = None) -> FetchResult[Any]:
        effective_etag = self._settings.use_etag if use_etag is None else use_etag
        return await self._get_json("/locations/all", use_etag=effective_etag)

    async def fetch_tariffs(self, *, use_etag: bool | None = None) -> FetchResult[Any]:
        effective_etag = self._settings.use_etag if use_etag is None else use_etag
        return await self._get_json("/tariffs/all", use_etag=effective_etag)

    async def fetch_statuses(self) -> FetchResult[Any]:
        # Never use ETag for statuses so startup and MQTT reconnect always reconcile full state.
        return await self._get_json("/locations/statuses/all", use_etag=False)
