# Async HTTP client: the aiohttp event-loop counterpart of lib/http.py, keeping the same browser steps and outcome classification.
"""Asynchronous guest client used by the asyncio load tests.

The flow mirrors :mod:`loadtest.lib.http` exactly: login form with CSRF,
search, confirmation page, then the booking POST.  The only difference is
that a single event loop owns every virtual user, so the barrier release
happens inside the loop instead of on OS threads.
"""

import html
import re
import time

import aiohttp


_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')
_FLASH_RE = re.compile(
    r'<p class="flash\s+([^"]+)"[^>]*>(.*?)</p>', re.IGNORECASE | re.DOTALL
)
_DETAIL_RE = re.compile(r"/guest/bookings/(\d+)")


class FlowError(RuntimeError):
    """The browser-level flow could not be completed (login, CSRF, page shape)."""


def hidden_fields(page):
    fields = {}
    for tag in _INPUT_RE.findall(page):
        attrs = {key.lower(): html.unescape(value) for key, value in _ATTR_RE.findall(tag)}
        if attrs.get("type", "").lower() == "hidden" and attrs.get("name"):
            fields[attrs["name"]] = attrs.get("value", "")
    return fields


def flash_messages(page):
    messages = []
    for category, body in _FLASH_RE.findall(page):
        text = re.sub(r"<[^>]+>", " ", body)
        messages.append((category.strip(), html.unescape(re.sub(r"\s+", " ", text)).strip()))
    return messages


def booking_id_from_url(url):
    match = _DETAIL_RE.search(url)
    return int(match.group(1)) if match else None


class AsyncGuestClient:
    """One logged-in guest browser session backed by aiohttp."""

    def __init__(self, email, password, base_url, session, timeout=30):
        self.email = email
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    async def login(self):
        async with self.session.get(f"{self.base_url}/login", timeout=self.timeout) as page:
            token = hidden_fields(await page.text()).get("csrf_token")
        if not token:
            raise FlowError(f"login page for {self.email} has no CSRF token")
        async with self.session.post(
            f"{self.base_url}/login",
            data={
                "csrf_token": token,
                "email": self.email,
                "password": self.password,
                "submit": "Sign in",
            },
            timeout=self.timeout,
            allow_redirects=True,
        ) as response:
            body = await response.text()
            if "/guest" not in str(response.url):
                raise FlowError(
                    f"login failed for {self.email}: {response.url} {flash_messages(body)}"
                )

    async def search_api(self, check_in, check_out, guests=1):
        async with self.session.get(
            f"{self.base_url}/api/search",
            params={"check_in": check_in, "check_out": check_out, "guests": guests},
            timeout=self.timeout,
        ) as response:
            await response.read()
            return response.status

    async def search_api_data(self, check_in, check_out, guests=1):
        """Return ``(status, json)`` so a booking can pick an offered room type."""

        async with self.session.get(
            f"{self.base_url}/api/search",
            params={"check_in": check_in, "check_out": check_out, "guests": guests},
            timeout=self.timeout,
        ) as response:
            status = response.status
            try:
                data = await response.json()
            except Exception:  # noqa: BLE001 - invalid JSON is reported as no offer
                data = None
            return status, data

    async def bookings_page(self):
        async with self.session.get(
            f"{self.base_url}/guest/bookings", timeout=self.timeout
        ) as response:
            await response.read()
            return response.status

    async def prepare_booking(self, room_type_id, check_in, check_out, guests=1):
        started = time.perf_counter()
        async with self.session.get(
            f"{self.base_url}/guest/book/{room_type_id}",
            params={"check_in": check_in, "check_out": check_out, "guests": guests},
            timeout=self.timeout,
            allow_redirects=True,
        ) as response:
            page = await response.text()
            status = response.status
            final_url = str(response.url)
        elapsed = (time.perf_counter() - started) * 1000
        fields = hidden_fields(page)
        if status != 200 or "/guest/book/" not in final_url:
            return None, elapsed, flash_messages(page)
        if "csrf_token" not in fields or "quote" not in fields:
            return None, elapsed, [("error", "confirmation page has no booking form")]
        fields.update({
            "guests": str(guests),
            "expected_arrival": "15:00",
            "note": "async load test",
            "submit": "Confirm booking",
        })
        return fields, elapsed, []

    async def submit_booking(self, fields):
        started = time.perf_counter()
        async with self.session.post(
            f"{self.base_url}/guest/book",
            data=fields,
            timeout=self.timeout,
            allow_redirects=True,
        ) as response:
            page = await response.text()
            status = response.status
            final_url = str(response.url)
        elapsed = (time.perf_counter() - started) * 1000
        booking_id = booking_id_from_url(final_url)
        messages = flash_messages(page)
        text = page.casefold()
        if status >= 500:
            outcome = "http_error"
        elif booking_id is not None:
            outcome = "success"
        elif "rooms are busy" in text:
            outcome = "busy"
        elif "no single room covers" in text or "room type is unavailable" in text:
            outcome = "sold_out"
        elif "price changed" in text:
            outcome = "price_changed"
        elif "belongs to a different booking" in text:
            outcome = "idempotency_mismatch"
        elif status == 400:
            outcome = "invalid"
        elif messages:
            outcome = "rejected"
        else:
            outcome = "unknown"
        return {
            "status_code": status,
            "latency_ms": elapsed,
            "outcome": outcome,
            "booking_id": booking_id,
            "detail": "; ".join(message for _, message in messages)[:240],
            "url": final_url,
        }


def async_public_client(base_url, session, timeout=30):
    """Anonymous async client used by the browse workload."""

    class PublicClient:
        async def search_api(self, check_in, check_out, guests=1):
            async with session.get(
                f"{base_url}/api/search",
                params={"check_in": check_in, "check_out": check_out, "guests": guests},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                await response.read()
                return response.status

        async def search_page(self, check_in, check_out, guests=1, bed_type="all"):
            async with session.get(
                f"{base_url}/guest/",
                params={
                    "check_in": check_in,
                    "check_out": check_out,
                    "guests": guests,
                    "bed_type": bed_type,
                },
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                await response.read()
                return response.status

    return PublicClient()


def new_session():
    """A cookie jar that accepts cookies on 127.0.0.1 (no TLS host check)."""

    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        connector=aiohttp.TCPConnector(limit=4, force_close=False),
        headers={
            "User-Agent": "hero-loadtest-async/1.0 (COMP3019J)",
            "Accept-Language": "en",
        },
    )
