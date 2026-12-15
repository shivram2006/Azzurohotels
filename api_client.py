import logging
import threading
import time
from typing import Any, Dict, List, Optional

import requests

from config import HOTEL_API_BASE, HOTEL_API_KEY, MIN_REQUEST_INTERVAL_SEC

logger = logging.getLogger("hotel.api")


class HotelAPIError(Exception):
    def __init__(self, status_code: int, message: str, body: Any = None):
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code
        self.body = body


class HotelAPIClient:
    """Rate-limited client for the Azzurro Hotels API."""

    def __init__(
        self,
        base_url: str = HOTEL_API_BASE,
        api_key: str = HOTEL_API_KEY,
        min_interval: float = MIN_REQUEST_INTERVAL_SEC,
    ):
        if not api_key:
            raise ValueError("HOTEL_API_KEY is not set. Check your .env file.")
        self.base_url = base_url.rstrip("/")
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last_request_ts = 0.0

        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def _wait_rate_limit(self) -> None:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
            self._last_request_ts = time.monotonic()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        retries: int = 3,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        last_exc: Optional[Exception] = None

        for attempt in range(retries):
            self._wait_rate_limit()
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    json=json_body,
                    timeout=10,
                )
                if resp.status_code == 429 or resp.status_code >= 500:
                    wait = 0.5 * (2**attempt)
                    logger.warning(
                        "%s %s returned %s, retrying in %.1fs...",
                        method,
                        path,
                        resp.status_code,
                        wait,
                    )
                    time.sleep(wait)
                    continue

                try:
                    data = resp.json() if resp.content else {}
                except ValueError:
                    data = {"raw": resp.text}

                if not resp.ok:
                    raise HotelAPIError(resp.status_code, resp.text, data)

                return data
            except requests.RequestException as exc:
                last_exc = exc
                wait = 0.5 * (2**attempt)
                logger.warning(
                    "%s %s network error (%s), retrying in %.1fs...",
                    method,
                    path,
                    exc,
                    wait,
                )
                time.sleep(wait)

        raise HotelAPIError(
            0, f"Request failed after {retries} attempts: {last_exc}"
        )

    def get_status(self) -> Dict[str, Any]:
        return self._request("GET", "/status")

    def get_rooms(self) -> Dict[str, Any]:
        return self._request("GET", "/rooms")

    def get_bookings(self) -> Dict[str, Any]:
        return self._request("GET", "/bookings")

    def get_events(self, after: int | str = 0) -> Dict[str, Any]:
        return self._request("GET", "/events", params={"after": after})

    def assign_room(self, booking_id: str, room: int | str) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/assign",
            json_body={"booking_id": booking_id, "room": room},
        )

    def clean_room(self, room: int | str) -> Dict[str, Any]:
        return self._request("POST", "/clean", json_body={"room": room})

    def repair_room(self, room: int | str) -> Dict[str, Any]:
        return self._request("POST", "/repair", json_body={"room": room})

    def reply_message(
        self,
        message_id: str,
        text: str,
        topics: List[str],
        escalate: bool,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/reply",
            json_body={
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            },
        )
