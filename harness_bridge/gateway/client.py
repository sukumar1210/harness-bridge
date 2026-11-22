from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from harness_bridge.core.exceptions import (
    BridgeLinkAdmissionError,
    BridgeLinkAuthenticationError,
    BridgeLinkNetworkError,
)

logger = logging.getLogger("harness-bridge.gateway")


class BridgeLinkGatewayClient:
    """Async HTTP/SSE gateway client for the Bridge-Link Control Plane."""

    def __init__(
        self,
        base_url: str,
        token: str,
        session_id: str,
        device_id: str,
        client: httpx.AsyncClient | None = None,
        retry_delays: list[float] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.session_id = session_id
        self.device_id = device_id
        self._external_client = client
        self.retry_delays = retry_delays if retry_delays is not None else [0.5, 1.5, 3.0]
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Session-ID": self.session_id,
            "X-Device-ID": self.device_id,
            "Content-Type": "application/json",
        }

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        json_data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        """Execute HTTP request with exponential backoff retry cushioning."""
        attempts = max_attempts if max_attempts is not None else len(self.retry_delays)
        url = f"{self.base_url}{path}"

        for attempt in range(attempts):
            try:
                if self._external_client is not None:
                    resp = await self._external_client.request(
                        method,
                        url,
                        headers=self.headers,
                        json=json_data,
                        params=params,
                    )
                else:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.request(
                            method,
                            url,
                            headers=self.headers,
                            json=json_data,
                            params=params,
                        )

                # Direct authentication failure
                if resp.status_code == 401:
                    raise BridgeLinkAuthenticationError(
                        "Bridge-Link token is invalid or expired. "
                        "Run 'harness-bridge setup --mode bridge-link' or set HARNESS_BRIDGE_LINK_TOKEN."
                    )

                # Admission / authorization failure
                if resp.status_code == 403:
                    try:
                        err_detail = resp.json().get("detail", resp.text)
                    except Exception:
                        err_detail = resp.text
                    raise BridgeLinkAdmissionError(f"Bridge-Link admission forbidden: {err_detail}")

                # Transient server errors: 502, 503, 504 warrant retry
                if resp.status_code in (502, 503, 504):
                    if attempt < attempts - 1:
                        delay = self.retry_delays[min(attempt, len(self.retry_delays) - 1)]
                        logger.warning(
                            "Transient HTTP %d from Bridge-Link. Retrying in %.2fs (attempt %d/%d)...",
                            resp.status_code,
                            delay,
                            attempt + 1,
                            attempts,
                        )
                        await asyncio.sleep(delay)
                        continue
                    resp.raise_for_status()

                resp.raise_for_status()
                return resp.json()

            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as err:
                if attempt < attempts - 1:
                    delay = self.retry_delays[min(attempt, len(self.retry_delays) - 1)]
                    logger.warning(
                        "Network error connecting to Bridge-Link (%s). Retrying in %.2fs (attempt %d/%d)...",
                        err,
                        delay,
                        attempt + 1,
                        attempts,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise BridgeLinkNetworkError(
                    f"Bridge-Link connection failed after {attempts} attempts: {err}"
                ) from err

        raise BridgeLinkNetworkError("Bridge-Link request failed: exhausted all retry attempts.")

    async def join_room(self, room_id: str, invite_token: str | None = None) -> dict[str, Any]:
        """Join a remote Bridge-Link multi-agent room using a signed invite token."""
        return await self._request_with_retry(
            "POST",
            f"/api/v1/rooms/{room_id}/join",
            json_data={"invite_token": invite_token or ""},
        )

    async def create_room(
        self,
        room_id: str,
        room_type: str = "standard",
        workspace_policy: str = "strict_single_project",
    ) -> dict[str, Any]:
        """Create a new coordination room on the Bridge-Link Control Plane."""
        return await self._request_with_retry(
            "POST",
            "/api/v1/rooms",
            json_data={
                "room_id": room_id,
                "room_type": room_type,
                "workspace_policy": workspace_policy,
            },
        )

    async def create_invite(
        self,
        room_id: str,
        role: str = "peer",
        max_uses: int = 1,
        expires_in_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Generate a capability invite ticket for admitting peers or leads."""
        return await self._request_with_retry(
            "POST",
            f"/api/v1/rooms/{room_id}/invites",
            json_data={
                "role": role,
                "max_uses": max_uses,
                "expires_in_seconds": expires_in_seconds,
            },
        )

    async def send_message(
        self,
        room_id: str,
        content: str,
        recipient_session_id: str | None = None,
        message_type: str = "text",
    ) -> dict[str, Any]:
        """Dispatch a dialogue message to a remote room or peer."""
        return await self._request_with_retry(
            "POST",
            f"/api/v1/rooms/{room_id}/messages",
            json_data={
                "recipient_session_id": recipient_session_id,
                "message_type": message_type,
                "content": content,
            },
        )

    async def get_messages(
        self,
        room_id: str,
        limit: int = 50,
        since: float | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve recent dialogue history from a remote room."""
        params: dict[str, Any] = {"limit": limit}
        if since is not None:
            params["since"] = since
        result = await self._request_with_retry(
            "GET",
            f"/api/v1/rooms/{room_id}/messages",
            params=params,
        )
        return result.get("messages", [])

    async def list_peers(self, room_id: str) -> list[dict[str, Any]]:
        """List active participants and roles in a remote room."""
        result = await self._request_with_retry(
            "GET",
            f"/api/v1/rooms/{room_id}/peers",
        )
        return result.get("peers", [])
