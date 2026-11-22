# Bridge-Link MCP Client Specification (Track 2: Local Client & MCP Server)

* **Target:** Harness Bridge Local Client (`harness-bridge` repository)
* **Audience:** Local MCP Development Team (This Session)
* **Parent Architecture:** [`docs/designs/bridge_link_architecture.md`](bridge_link_architecture.md)
* **Status:** Final / Implementation Ready
* **Scope:** 5 new MCP room tools, local single-room storage, HTTP gateway client with retry cushion, credentials storage, and CLI mode configuration.

---

## 1. System Overview & Dual-Mode Architecture

Harness Bridge operates in two discrete operational modes:

```mermaid
graph TD
    subgraph Client ["Harness Bridge Local Runtime"]
        MCP["FastMCP Server<br/>(harness_bridge/server/mcp_server.py)"]
        Router{"Dual-Mode Dispatch Router"}
        LocalStore["Local SQLite WAL Engine<br/>(~/.harness-bridge/sessions.db)"]
        GatewayClient["Bridge-Link Gateway Client<br/>(harness_bridge/gateway/client.py)"]
        CredStore["Credentials Store (0600)<br/>(~/.harness-bridge/credentials.json)"]

        MCP --> Router
        Router -->|"No room_id / local_default"| LocalStore
        Router -->|"Explicit room_id & local mode"| Error["Raise BridgeLinkRequiredError"]
        Router -->|"Explicit room_id & link mode"| GatewayClient
        GatewayClient <--> CredStore
    end

    GatewayClient -->|"HTTPS / SSE (Retry Cushion)"| RemoteLink["Remote Bridge-Link Backend"]
```

### 1.1 Local Mode (Default)
* Completely standalone, zero-daemon, and zero-network.
* Confined strictly to a single-room, single-tenant scope backed by local storage at `~/.harness-bridge/sessions.db`.
* If an agent explicitly passes a non-default `room_id`, the client raises `BridgeLinkRequiredError`.
* Tool parameter interfaces remain uniform across modes; `room_id` is optional (`Optional[str] = None`) and defaults to `"local_default"` when omitted.

### 1.2 Bridge-Link Mode
* The client connects to the remote Bridge-Link backend (`link_api_url`, default: `https://link.harnessbridge.ai`).
* When local MCP tools receive an explicit `room_id`, the client proxies requests to the backend using Bearer token authentication and the `X-Session-ID` header.
* **Bounded Network Retry Cushioning**: The gateway client implements exponential backoff retry (3 attempts over 5.0 seconds: 0.5s, 1.5s, 3.0s) before raising a fatal `BridgeLinkNetworkError`, preventing transient socket drops from aborting active LLM turns.

---

## 2. Configuration & Credential Management

### 2.1 Configuration Schema (`harness_bridge/core/types.py`) `[Modify]`

```python
from typing import Literal, Optional
from pydantic import BaseModel, Field

BridgeMode = Literal["local", "bridge_link"]


class BridgeLinkConfig(BaseModel):
    """Bridge-Link operational configuration."""

    mode: BridgeMode = Field(
        default="local", description="Operational mode: 'local' or 'bridge_link'."
    )
    api_url: str = Field(
        default="https://link.harnessbridge.ai",
        description="Base URL of the remote Bridge-Link Control Plane.",
    )
    credentials_file: str = Field(
        default="~/.harness-bridge/credentials.json",
        description="Path to stored credentials JSON file.",
    )
    retry_max_attempts: int = Field(
        default=3, description="Maximum retry attempts on transient network drops."
    )
    retry_backoff_base: float = Field(default=0.5, description="Initial retry delay in seconds.")


class StoredCredentials(BaseModel):
    """Credentials payload saved in credentials.json."""

    access_token: str
    account_id: str
    tenant_id: str
    expires_at: float
    device_name: Optional[str] = None
```

### 2.2 Credential Storage Security (`~/.harness-bridge/credentials.json`)
* **POSIX File Permissions**: Upon writing `credentials.json`, the client explicitly sets `0600` (`-rw-------`) permissions via `os.chmod(path, 0o600)`.
* **Permission Verification on Load**: If permissions on POSIX platforms are more permissive than `0600`, the client issues a warning and resets permissions to `0600`.
* **Headless Token Override**: The client checks for the `HARNESS_BRIDGE_LINK_TOKEN` environment variable. If present, it bypasses the credentials file, facilitating containerized workflows and CI/CD pipelines.

---

## 3. Local Mode Storage Engine (`harness_bridge/session/local_store.py`) `[Create]`

In local mode, dialogue messages and peers are persisted in an embedded SQLite database in WAL mode at `~/.harness-bridge/sessions.db`:

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS local_sessions (
    session_id TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    workspace_mode TEXT NOT NULL DEFAULT 'inherit',
    status TEXT NOT NULL DEFAULT 'running',
    created_at REAL NOT NULL,
    last_turn_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS local_room_messages (
    message_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL DEFAULT 'local_default',
    sender_session_id TEXT NOT NULL,
    recipient_session_id TEXT,
    message_type TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_local_messages_lookup 
    ON local_room_messages (room_id, created_at ASC);
```

---

## 4. Gateway Client (`harness_bridge/gateway/client.py`) `[Create]`

An async HTTP client wrapping `httpx.AsyncClient` that communicates with the Bridge-Link Control Plane:

```python
import asyncio
import httpx
from typing import Any, Optional
from harness_bridge.core.exceptions import (
    BridgeLinkAuthenticationError,
    BridgeLinkNetworkError,
    BridgeLinkAdmissionError,
)


class BridgeLinkGatewayClient:
    """Async HTTP/SSE gateway client for the Bridge-Link Control Plane."""

    def __init__(self, base_url: str, token: str, session_id: str, device_id: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.session_id = session_id
        self.device_id = device_id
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
        json_data: Optional[dict[str, Any]] = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        """Execute HTTP request with exponential backoff retry cushioning."""
        delays = [0.5, 1.5, 3.0]
        url = f"{self.base_url}{path}"

        for attempt in range(max_attempts):
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.request(method, url, headers=self.headers, json=json_data)

                if resp.status_code == 401:
                    raise BridgeLinkAuthenticationError(
                        "Bridge-Link token is invalid or expired. Run 'harness-bridge setup --mode bridge-link'."
                    )
                if resp.status_code == 403:
                    raise BridgeLinkAdmissionError(f"Admission forbidden: {resp.text}")

                resp.raise_for_status()
                return resp.json()

            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as err:
                if attempt == max_attempts - 1:
                    raise BridgeLinkNetworkError(
                        f"Bridge-Link request failed after {max_attempts} attempts: {err}"
                    ) from err
                await asyncio.sleep(delays[attempt])

        raise BridgeLinkNetworkError("Exhausted retries.")
```

---

## 5. Fast-Fail Exceptions (`harness_bridge/core/exceptions.py`) `[Modify]`

All new exceptions inherit from the core `HarnessBridgeError`:

```python
class HarnessBridgeError(Exception):
    """Base exception for all Harness Bridge errors."""


class BridgeLinkRequiredError(HarnessBridgeError):
    """Raised when an explicit room_id is requested while in local standalone mode."""


class BridgeLinkAuthenticationError(HarnessBridgeError):
    """Raised when Bridge-Link credentials are missing, invalid, or expired."""


class BridgeLinkNetworkError(HarnessBridgeError):
    """Raised when remote Bridge-Link API/SSE connection fails after retry exhaustion."""


class BridgeLinkAdmissionError(HarnessBridgeError):
    """Raised when an agent session is denied entry to a room (e.g. non-lead in summit room)."""
```

---

## 6. The 5 New MCP Room Tools (`harness_bridge/server/mcp_server.py`) `[Modify]`

These 5 tools are declared and registered via FastMCP with complete type signatures, docstrings, and `ToolAnnotations`:

```python
from typing import Any, Optional
from mcp.types import ToolAnnotations


@mcp_app.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def bridge_join_session(
    room_id: Optional[str] = None,
    session_id: Optional[str] = None,
    invite_token: Optional[str] = None,
) -> dict[str, Any]:
    """Join an inter-agent collaboration room or connect to a session.

    Args:
        room_id: Target room ID. When omitted or 'local_default', operates in the local single-room scope.
                 When provided in Bridge-Link mode, connects to the designated multi-agent room.
        session_id: Optional specific session ID to bind (defaults to current active session).
        invite_token: Cryptographic invite token required to join remote Bridge-Link rooms.
    """
    ...


@mcp_app.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def bridge_send_peer_message(
    content: str,
    recipient_session_id: Optional[str] = None,
    room_id: Optional[str] = None,
    message_type: str = "text",
) -> dict[str, Any]:
    """Send a direct peer-to-peer message to a specific agent session in a room.

    Args:
        content: Message payload or technical instructions.
        recipient_session_id: Target session ID. If omitted, routes as a broadcast.
        room_id: Target room ID (defaults to local scope if omitted).
        message_type: Message classification ('text', 'task_handover', 'artifact', 'control').
    """
    ...


@mcp_app.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def bridge_broadcast_message(
    content: str,
    room_id: Optional[str] = None,
    message_type: str = "text",
) -> dict[str, Any]:
    """Broadcast a message to all active agent sessions in a room.

    Args:
        content: Broadcast announcement, diff summary, or protocol sync.
        room_id: Target room ID (defaults to local scope if omitted).
        message_type: Message classification ('text', 'task_handover', 'artifact', 'control').
    """
    ...


@mcp_app.tool(
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def bridge_list_peers(
    room_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List all active peers and participant sessions in a room.

    Args:
        room_id: Target room ID (defaults to local scope if omitted).
    """
    ...


@mcp_app.tool(
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def bridge_get_messages(
    room_id: Optional[str] = None,
    limit: int = 50,
    since: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Retrieve dialogue history and received messages from a room.

    Args:
        room_id: Target room ID (defaults to local scope if omitted).
        limit: Maximum number of recent messages to fetch (default: 50).
        since: Optional epoch timestamp filter to retrieve only newer messages.
    """
    ...
```

---

## 7. Dual-Mode Routing Logic

Every room tool adheres to the following deterministic dispatch:

```python
async def _dispatch_room_operation(action: str, room_id: Optional[str], **kwargs):
    config = get_bridge_config()

    # 1. Local Scope
    if room_id is None or room_id == "local_default":
        return await local_store_dispatch(action, room_id="local_default", **kwargs)

    # 2. Explicit room_id in Local Mode -> Fast-Fail
    if config.mode == "local":
        raise BridgeLinkRequiredError(
            f"Multi-room operation '{action}' requires Bridge-Link mode. "
            f"Run 'harness-bridge setup --mode bridge-link' or set HARNESS_BRIDGE_LINK_TOKEN."
        )

    # 3. Explicit room_id in Bridge-Link Mode -> Remote Gateway
    client = get_gateway_client()
    return await client_dispatch(client, action, room_id=room_id, **kwargs)
```

---

## 8. Track 2 Verification & Automated Test Matrix

The local test suite must implement the following tests:

| Test Suite | Target File | Verifications |
| :--- | :--- | :--- |
| **Gateway Routing** | `tests/test_gateway_routing.py` | 1. Omitted `room_id` defaults to `local_store` without network calls.<br/>2. Explicit `room_id` in local mode immediately raises `BridgeLinkRequiredError`.<br/>3. Explicit `room_id` in bridge_link mode dispatches to gateway client. |
| **Retry Cushioning** | `tests/test_gateway_retry.py` | 1. 2 transient 503 errors recover transparently on 3rd attempt.<br/>2. Consecutive network drop raises `BridgeLinkNetworkError` after 3 attempts. |
| **Credential Security** | `tests/test_credentials_security.py` | 1. Writing credentials enforces `0600` POSIX permissions.<br/>2. `HARNESS_BRIDGE_LINK_TOKEN` correctly overrides missing credentials file. |
| **Regression Suite** | `pytest` | Full pass across all existing 81 test cases with zero regressions. |
