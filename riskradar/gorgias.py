"""Gorgias access: a real REST client (API key auth) and a file-backed mock with the same interface.

Real API notes (developers.gorgias.com, checked Dec 2026):
- Rate limit is 2 calls/second per account, burst 40, HTTP 429 with Retry-after. The limit is shared
  with every other app the brand runs, so we default to 1 call/second.
- GET /api/tickets supports order_by=updated_datetime:desc, cursor pagination, limit<=100.
- GET /api/messages lists messages (filtered by ticket_id here: assumption to verify on a live account).
- Customer objects carry raw Shopify data under `integrations[<id>]` (orders list); history depth is
  not documented, see README.
"""
import json
import threading
import time
from pathlib import Path
from typing import Iterator, Protocol

import httpx

from .config import settings


class GorgiasError(Exception):
    pass


class TokenBucket:
    def __init__(self, rate_per_second: float, capacity: int = 40):
        self.rate = rate_per_second
        self.capacity = capacity
        self.tokens = float(min(capacity, 10))  # start modest: other apps may have used the burst
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            time.sleep(wait)


class GorgiasSource(Protocol):
    def test_connection(self) -> dict: ...
    def iter_tickets_updated_desc(self) -> Iterator[dict]: ...
    def list_messages(self, ticket_id) -> list[dict]: ...
    def get_customer(self, customer_id) -> dict: ...
    def ticket_url(self, ticket_id) -> str: ...


class GorgiasClient:
    def __init__(self, subdomain: str, email: str, api_key: str, calls_per_second: float | None = None):
        self.subdomain = subdomain
        self.base = f"https://{subdomain}.gorgias.com/api"
        self.http = httpx.Client(auth=(email, api_key), timeout=30, headers={"Accept": "application/json"})
        self.bucket = TokenBucket(calls_per_second or settings.gorgias_calls_per_second)
        self.calls = 0

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(6):
            self.bucket.acquire()
            self.calls += 1
            try:
                resp = self.http.get(self.base + path, params=params)
            except httpx.HTTPError as exc:
                if attempt == 5:
                    raise GorgiasError(f"network error: {exc.__class__.__name__}") from exc
                time.sleep(2**attempt)
                continue
            if resp.status_code == 429:
                time.sleep(float(resp.headers.get("Retry-after", "5")))
                continue
            if resp.status_code >= 500:
                time.sleep(2**attempt)
                continue
            if resp.status_code in (401, 403):
                raise GorgiasError("authentication failed: check subdomain, email and API key")
            if resp.status_code == 404:
                raise GorgiasError(f"not found: {path}")
            resp.raise_for_status()
            return resp.json()
        raise GorgiasError(f"gave up after retries: {path}")

    def test_connection(self) -> dict:
        data = self._get("/tickets", {"limit": 1})
        return {"ok": True, "sample_tickets": len(data.get("data", []))}

    def iter_tickets_updated_desc(self) -> Iterator[dict]:
        cursor = None
        while True:
            params = {"order_by": "updated_datetime:desc", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self._get("/tickets", params)
            yield from page.get("data", [])
            cursor = (page.get("meta") or {}).get("next_cursor")
            if not cursor:
                return

    def list_messages(self, ticket_id) -> list[dict]:
        out, cursor = [], None
        while True:
            params = {"ticket_id": ticket_id, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self._get("/messages", params)
            out.extend(page.get("data", []))
            cursor = (page.get("meta") or {}).get("next_cursor")
            if not cursor:
                return out

    def get_customer(self, customer_id) -> dict:
        return self._get(f"/customers/{customer_id}")

    def ticket_url(self, ticket_id) -> str:
        return f"https://{self.subdomain}.gorgias.com/app/ticket/{ticket_id}"


class MockGorgias:
    """Reads a JSON snapshot shaped like the Gorgias API (see mockdata.py). Subdomains starting with
    'demo' use this, so the whole product runs without a real Gorgias account."""

    def __init__(self, subdomain: str, root: str = "data/mock_gorgias"):
        self.subdomain = subdomain
        self.path = Path(root) / f"{subdomain}.json"
        self.calls = 0

    def _data(self) -> dict:
        if not self.path.exists():
            raise GorgiasError(f"no mock data for '{self.subdomain}' (run: python -m riskradar.cli mock-data)")
        return json.loads(self.path.read_text())

    def test_connection(self) -> dict:
        data = self._data()
        return {"ok": True, "sample_tickets": min(1, len(data["tickets"])), "mock": True}

    def iter_tickets_updated_desc(self) -> Iterator[dict]:
        tickets = sorted(self._data()["tickets"], key=lambda t: t["updated_datetime"], reverse=True)
        for i in range(0, len(tickets), 100):
            self.calls += 1
            yield from tickets[i : i + 100]

    def list_messages(self, ticket_id) -> list[dict]:
        self.calls += 1
        return [m for m in self._data()["messages"] if m["ticket_id"] == ticket_id]

    def get_customer(self, customer_id) -> dict:
        self.calls += 1
        for c in self._data()["customers"]:
            if c["id"] == customer_id:
                return c
        raise GorgiasError(f"customer {customer_id} not found")

    def ticket_url(self, ticket_id) -> str:
        return f"https://{self.subdomain}.gorgias.com/app/ticket/{ticket_id}"


def is_mock(subdomain: str) -> bool:
    return subdomain.startswith("demo")


def source_for(subdomain: str, email: str, api_key: str) -> GorgiasSource:
    if is_mock(subdomain):
        return MockGorgias(subdomain)
    return GorgiasClient(subdomain, email, api_key)
