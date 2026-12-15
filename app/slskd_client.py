"""Minimal client for the slskd REST API (api/v0)."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)


class SlskdError(RuntimeError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class SlskdUnavailableError(SlskdError):
    """slskd itself is unreachable or not connected to the Soulseek server."""


def classify_transfer_state(state: Any) -> str:
    """Map a slskd transfer state (string or flags enum) to a simple label."""
    if isinstance(state, str):
        value = state.lower()
        if "succeeded" in value:
            return "succeeded"
        if "errored" in value:
            return "errored"
        if "rejected" in value:
            return "rejected"
        if "timedout" in value or "timed out" in value:
            return "timedout"
        if "cancelled" in value or "canceled" in value:
            return "cancelled"
        if "inprogress" in value or "in progress" in value:
            return "in_progress"
        if "queued" in value or "requested" in value:
            return "queued"
        return "unknown"

    flags = int(state or 0)
    if flags & 32:
        return "succeeded"
    if flags & 256:
        return "errored"
    if flags & 512:
        return "rejected"
    if flags & 128:
        return "timedout"
    if flags & 64:
        return "cancelled"
    if flags & 8:
        return "in_progress"
    if flags & 2 or flags & 1:
        return "queued"
    return "unknown"


def is_remotely_queued(state: Any) -> bool:
    """True when the transfer is waiting in the peer's upload queue."""
    if isinstance(state, str):
        value = state.lower()
        return "queued" in value and "remotely" in value
    flags = int(state or 0)
    return bool(flags & 2) and bool(flags & 4096)


class SlskdClient:
    def __init__(self, base_url: str, api_key: str, timeout_s: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers.update({"X-API-Key": api_key, "Accept": "application/json"})

    def _request(self, method: str, path: str, json_body: Any) -> Any:
        url = f"{self.base_url}/api/v0{path}"
        last_error: Exception | None = None
        for attempt in range(5):
            try:
                response = self.session.request(
                    method, url, json=json_body, timeout=self.timeout_s
                )
            except requests.ConnectionError as error:
                last_error = error
                log.warning("slskd is not reachable yet (attempt %d/5): %s", attempt + 1, error)
                time.sleep(3)
                continue
            if response.status_code >= 400:
                raise SlskdError(
                    f"{method} {path} failed with {response.status_code}: {response.text[:500]}",
                    response.status_code,
                )
            if not response.content:
                return None
            return response.json()
        raise SlskdError(f"{method} {path} failed: slskd unreachable: {last_error}", 0)

    def start_search(self, text: str, timeout_s: int) -> str:
        payload = {
            "searchText": text,
            "searchTimeout": timeout_s * 1000,
            "responseLimit": 100,
            "fileLimit": 10000,
            "filterResponses": True,
        }
        result = self._request("POST", "/searches", payload)
        return str(result["id"])

    def wait_until_ready(self, timeout_s: int, poll_s: int) -> None:
        """Block until slskd is logged in to the Soulseek server, or raise."""
        deadline = time.monotonic() + timeout_s
        warned = False
        last_state = "unknown"
        while time.monotonic() < deadline:
            try:
                application = self._request("GET", "/application", None) or {}
                server = application.get("server") or {}
                last_state = str(server.get("state") or "unknown")
                if server.get("isLoggedIn"):
                    if warned:
                        log.info("slskd is logged in to the Soulseek server again")
                    return
            except SlskdError as error:
                last_state = str(error)
            if not warned:
                log.warning(
                    "slskd is not logged in to the Soulseek server (%s); waiting up to %ss",
                    last_state,
                    timeout_s,
                )
                warned = True
            time.sleep(poll_s)
        raise SlskdUnavailableError(
            f"slskd was not logged in to the Soulseek server after {timeout_s}s "
            f"(last state: {last_state})",
            0,
        )

    def get_search(self, search_id: str) -> dict[str, Any]:
        return self._request("GET", f"/searches/{search_id}?includeResponses=true", None)

    def delete_search(self, search_id: str) -> None:
        self._request("DELETE", f"/searches/{search_id}", None)

    def enqueue(self, username: str, files: list[tuple[str, int]]) -> dict[str, Any]:
        payload = [{"filename": filename, "size": size} for filename, size in files]
        result = self._request("POST", f"/transfers/downloads/{quote(username, safe='')}", payload)
        return result or {}

    def get_user_downloads(self, username: str) -> list[dict[str, Any]]:
        try:
            result = self._request(
                "GET", f"/transfers/downloads/{quote(username, safe='')}", None
            )
        except SlskdError as error:
            if error.status_code == 404:
                return []
            raise
        return (result or {}).get("directories", [])

    def find_transfer(self, username: str, filename: str) -> dict[str, Any] | None:
        for directory in self.get_user_downloads(username):
            for transfer in directory.get("files") or []:
                if transfer.get("filename") == filename:
                    return transfer
        return None

    def cancel_download(self, username: str, transfer_id: str) -> None:
        try:
            self._request(
                "DELETE",
                f"/transfers/downloads/{quote(username, safe='')}/{transfer_id}",
                None,
            )
        except SlskdError as error:
            log.warning("could not cancel transfer %s for %s: %s", transfer_id, username, error)
