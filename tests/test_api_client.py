"""Tests for AfirRestClient headers, ETag handling, and transient retries."""

from __future__ import annotations

import unittest

import httpx

from ariya.api_client import AfirRestClient
from ariya.config import Settings


class AfirRestClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_required_headers_and_caches_etag(self) -> None:
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            if request.headers.get("If-None-Match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                json=[{"countryCode": "FI", "partyId": "ABC", "id": "FI*ABC"}],
                headers={"ETag": '"v1"'},
            )

        settings = Settings.from_env({"DIGITRAFFIC_USER": "TestOrg/Ariya"})
        transport = httpx.MockTransport(handler)
        async with AfirRestClient(settings, transport=transport, retry_base_delay=0.01) as client:
            first = await client.fetch_operators()
            self.assertFalse(first.not_modified)
            self.assertEqual(first.etag, '"v1"')
            self.assertEqual(len(first.data), 1)

            second = await client.fetch_operators()
            self.assertTrue(second.not_modified)
            self.assertIsNone(second.data)

        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[0].headers["Digitraffic-User"], "TestOrg/Ariya")
        self.assertIn("gzip", seen_requests[0].headers["Accept-Encoding"])
        self.assertEqual(seen_requests[1].headers["If-None-Match"], '"v1"')

    async def test_statuses_never_uses_etag(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            self.assertNotIn("If-None-Match", request.headers)
            return httpx.Response(
                200,
                json={"statuses": []},
                headers={"ETag": '"s1"'},
            )

        settings = Settings.from_env({"DIGITRAFFIC_USER": "TestOrg/Ariya", "AFIR_USE_ETAG": "true"})
        async with AfirRestClient(
            settings, transport=httpx.MockTransport(handler), retry_base_delay=0.01
        ) as client:
            r1 = await client.fetch_statuses()
            r2 = await client.fetch_statuses()
            self.assertFalse(r1.not_modified)
            self.assertFalse(r2.not_modified)
        self.assertEqual(calls, 2)

    async def test_retries_on_503_then_succeeds(self) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return httpx.Response(503, headers={"Retry-After": "0"})
            return httpx.Response(200, json={"tariffs": []})

        settings = Settings.from_env({"AFIR_HTTP_MAX_RETRIES": "3"})
        async with AfirRestClient(
            settings, transport=httpx.MockTransport(handler), retry_base_delay=0.005
        ) as client:
            res = await client.fetch_tariffs()
            self.assertEqual(res.data, {"tariffs": []})
        self.assertEqual(attempts, 3)


if __name__ == "__main__":
    unittest.main()
