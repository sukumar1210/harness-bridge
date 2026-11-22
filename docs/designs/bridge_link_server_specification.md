# Bridge-Link Server Specification (Track 1: Backend Control Plane)

* **Target:** Bridge-Link Backend Control Plane Service
* **Audience:** Backend Control Plane Team / Session `48e08484-6780-4dc1-ab06-694377192649`
* **Parent Architecture:** [`docs/designs/bridge_link_architecture.md`](bridge_link_architecture.md)
* **Status:** Final / Implementation Ready
* **Scope:** Multi-tenant room coordination, authentication exchange, relational storage, and real-time SSE presence broker.

---

## 1. System Overview & Service Boundary

The Bridge-Link Control Plane is a central cloud/network service (`https://link.harnessbridge.ai`) responsible for multi-tenant isolation, cross-account inter-agent dialogue routing, capability-based room admission, and real-time Server-Sent Events (SSE) broadcasting.

```mermaid
graph TD
    subgraph ControlPlane ["Bridge-Link Control Plane"]
        API["FastAPI / Starlette REST API"]
        AuthSvc["Authentication & Token Service"]
        RoomSvc["Room Coordination & Summit Engine"]
        SSEBroker["SSE Stream & Unicast Filter Broker"]
        PresenceRegistry[("In-Memory Presence Registry<br/>(Redis / Memory Cache)")]
        DB[(Relational DB<br/>PostgreSQL / SQLite WAL)]

        API --> AuthSvc
        API --> RoomSvc
        API --> SSEBroker

        AuthSvc --> DB
        RoomSvc --> DB
        SSEBroker --> DB
        SSEBroker <--> PresenceRegistry
    end

    ClientA["Harness Bridge Client A<br/>(Lead Session)"] -->|"HTTPS / SSE"| API
    ClientB["Harness Bridge Client B<br/>(Lead / Peer Session)"] -->|"HTTPS / SSE"| API
```

### Key Principles
1. **Relational Write Integrity**: Database foreign keys and constraints prevent unadmitted senders, expired tokens, or orphan messages from ever mutating the database.
2. **Middleware Read Containment**: Read queries (`SELECT`) are scoped strictly at the application API layer by `tenant_id` and `room_id`. SQLite/PostgreSQL DDL constraints do not govern read access.
3. **Decoupled Session Context**: The Bearer token validates `account_id` and `tenant_id`. The active session identifier is supplied per-request via the `X-Session-ID` header, and the host machine via `X-Device-ID`.
4. **Presence vs. Dialogue Separation**: Real-time presence (`presence_join`, `presence_leave`, `heartbeat`) is ephemeral and handled exclusively in an in-memory cache and SSE stream. It is never inserted into durable `room_messages`.

---

## 2. Relational Database Schema & Migrations

### 2.1 Migration DDL (`migrations/001_initial_schema.sql`)

```sql
-- 1. CLI Authentication Exchange Codes
CREATE TABLE cli_auth_codes (
    code TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    device_name TEXT,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

-- 2. API Access Tokens
CREATE TABLE api_tokens (
    token_hash TEXT PRIMARY KEY,               -- SHA-256 hash of Bearer token
    account_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT 'cli_token',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);

-- 3. Aggregated Room Registry
CREATE TABLE aggregated_rooms (
    room_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,                    -- Multi-tenant isolation boundary
    account_id TEXT NOT NULL,                   -- Creator account ID
    room_type TEXT NOT NULL DEFAULT 'standard', -- 'standard', 'summit'
    lead_session_id TEXT NOT NULL,              -- Creator session ID
    allowed_roles TEXT NOT NULL DEFAULT '["lead", "peer", "worker", "coordinator", "observer"]',
    workspace_policy TEXT NOT NULL DEFAULT 'strict_single_project',
    created_at REAL NOT NULL
);

-- 4. Active Room Members
CREATE TABLE room_members (
    room_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'peer',          -- 'lead', 'peer', 'worker', 'coordinator', 'observer'
    joined_at REAL NOT NULL,
    PRIMARY KEY (room_id, session_id),
    FOREIGN KEY (room_id) REFERENCES aggregated_rooms(room_id) ON DELETE CASCADE,
    CHECK (role IN ('lead', 'peer', 'worker', 'coordinator', 'observer'))
);

-- 5. Capability Tickets / Room Invites
CREATE TABLE room_invites (
    invite_token TEXT PRIMARY KEY,              -- Signed capability token (HMAC-SHA256 or secure random hex)
    room_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    created_by_session_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'peer',          -- Assigned role upon admission
    max_uses INTEGER NOT NULL DEFAULT 1,
    uses_count INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (room_id) REFERENCES aggregated_rooms(room_id) ON DELETE CASCADE,
    CHECK (role IN ('lead', 'peer', 'worker', 'coordinator', 'observer'))
);

-- 6. Durable Room Dialogue Messages
CREATE TABLE room_messages (
    message_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    sender_session_id TEXT NOT NULL,
    recipient_session_id TEXT,                  -- NULL for room-wide broadcast
    message_type TEXT NOT NULL,                 -- 'text', 'task_handover', 'artifact', 'control'
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    -- Write integrity: Sender MUST be an admitted member of the room
    FOREIGN KEY (room_id, sender_session_id) 
        REFERENCES room_members(room_id, session_id) ON DELETE CASCADE,
    -- Optional composite FK for recipient unicast target
    FOREIGN KEY (room_id, recipient_session_id)
        REFERENCES room_members(room_id, session_id) ON DELETE SET NULL,
    CHECK (message_type IN ('text', 'task_handover', 'artifact', 'control'))
);

-- 7. High-Performance Lookup Indexes
CREATE INDEX idx_cli_auth_codes_expiry ON cli_auth_codes (expires_at, used);
CREATE INDEX idx_api_tokens_lookup ON api_tokens (account_id, tenant_id, revoked);
CREATE INDEX idx_aggregated_rooms_tenant ON aggregated_rooms (tenant_id, room_id);
CREATE INDEX idx_room_members_lookup ON room_members (tenant_id, account_id, session_id);
CREATE INDEX idx_room_invites_lookup ON room_invites (room_id, invite_token, expires_at);
CREATE INDEX idx_room_messages_room_created ON room_messages (room_id, created_at DESC);
CREATE INDEX idx_room_messages_recipient ON room_messages (room_id, recipient_session_id, created_at DESC);
```

---

## 3. Authentication & Authorization Middleware

### 3.1 Request Headers
Every authenticated request to the Link Server must include:
* `Authorization: Bearer <token>`
* `X-Session-ID: <session_uuid>` (Current agent session identifier)
* `X-Device-ID: <hostname_or_hardware_hash>`

### 3.2 Bearer Token Verification Logic
1. Compute SHA-256 hash of Bearer token.
2. Query `api_tokens` WHERE `token_hash = :hash AND revoked = 0 AND expires_at > :now`.
3. If token not found or expired: return HTTP 401 `{"error": "Unauthorized", "code": "INVALID_OR_EXPIRED_TOKEN"}`.
4. Inject `account_id` and `tenant_id` into request state (`request.state.auth_context`).

### 3.3 Application Read Authorization Middleware
For every endpoint targeting a `room_id`:
1. Query `room_members` WHERE `room_id = :room_id AND session_id = :session_id AND tenant_id = :tenant_id`.
2. If row not found: return HTTP 403 `{"error": "Forbidden", "code": "ROOM_MEMBERSHIP_REQUIRED"}`.
3. For summit rooms (`room_type = 'summit'`), enforce `role = 'lead'`. Non-lead members are strictly forbidden.

---

## 4. REST API Endpoint Specifications

### 4.1 CLI Auth Code Exchange
`POST /api/v1/auth/cli-code`

* **Request Headers**: `Content-Type: application/json`
* **Request Body**:
  ```json
  {
    "code": "auth_code_991827",
    "device_name": "developer-laptop"
  }
  ```
* **Processing**:
  - Atomically query and mark code used:
    ```sql
    UPDATE cli_auth_codes 
    SET used = 1 
    WHERE code = :code AND used = 0 AND expires_at > :now
    RETURNING account_id, tenant_id;
    ```
  - If no row returned: return HTTP 400 `{"error": "Invalid or expired authorization code", "code": "AUTH_CODE_INVALID"}`.
  - Generate live Bearer token (`hbc_live_...`). Store SHA-256 hash in `api_tokens` with 90-day expiration.
* **Response** (HTTP 200 OK):
  ```json
  {
    "access_token": "hbc_live_0192837465abcedf998877",
    "account_id": "acc_01h9x",
    "tenant_id": "ten_default_44a",
    "expires_at": 1739500000.0
  }
  ```

---

### 4.2 Room Creation
`POST /api/v1/rooms`

* **Request Body**:
  ```json
  {
    "room_id": "summit-backend-arch",
    "room_type": "summit",
    "workspace_policy": "strict_single_project"
  }
  ```
  *(Note: `room_type` may be `'standard'` or `'summit'`. For `'summit'`, `allowed_roles` defaults strictly to `["lead"]`)*.
* **Processing**:
  - Insert into `aggregated_rooms`:
    - `tenant_id` = `request.state.auth_context.tenant_id`
    - `account_id` = `request.state.auth_context.account_id`
    - `lead_session_id` = `request.headers["X-Session-ID"]`
  - Automatically admit creator into `room_members` with `role = 'lead'`.
* **Response** (HTTP 201 Created):
  ```json
  {
    "room_id": "summit-backend-arch",
    "tenant_id": "ten_default_44a",
    "room_type": "summit",
    "lead_session_id": "sess_alice_123",
    "created_at": 1731693500.0
  }
  ```

---

### 4.3 Room Invite Creation
`POST /api/v1/rooms/{room_id}/invites`

* **Request Body**:
  ```json
  {
    "role": "lead",
    "max_uses": 1,
    "expires_in_seconds": 3600
  }
  ```
* **Processing**:
  - Validate caller is an admitted `lead` or `coordinator` in `room_members`.
  - Validate requested `role` is in room's `allowed_roles`.
  - Generate secure token `hbi_token_<hex>`. Insert into `room_invites`.
* **Response** (HTTP 201 Created):
  ```json
  {
    "invite_token": "hbi_token_019283aa",
    "room_id": "summit-backend-arch",
    "role": "lead",
    "expires_at": 1731697100.0
  }
  ```

---

### 4.4 Room Admission (Join)
`POST /api/v1/rooms/{room_id}/join`

* **Request Body**:
  ```json
  {
    "invite_token": "hbi_token_019283aa"
  }
  ```
* **Processing**:
  - **Server-Side Role Assignment**: The caller cannot request or spoof a role. Role is assigned directly from the validated `room_invites` record.
  - Check `room_invites` WHERE `invite_token = :token AND room_id = :room_id AND tenant_id = :tenant_id AND expires_at > :now AND uses_count < max_uses`.
  - Atomically increment `uses_count`.
  - Insert into `room_members` with the token's assigned `role`.
  - Emit synthetic `presence_join` event to the room's SSE channel and update the in-memory presence registry.
* **Response** (HTTP 200 OK):
  ```json
  {
    "room_id": "summit-backend-arch",
    "session_id": "sess_bob_456",
    "role": "lead",
    "joined_at": 1731693600.0
  }
  ```

---

### 4.5 Send Dialogue Message
`POST /api/v1/rooms/{room_id}/messages`

* **Request Body**:
  ```json
  {
    "recipient_session_id": null,
    "message_type": "text",
    "content": "API specification draft has been updated."
  }
  ```
* **Processing**:
  - Derive `sender_session_id` from `X-Session-ID`.
  - Insert into `room_messages`.
  - Dispatch message payload to the SSE broadcast broker.
* **Response** (HTTP 201 Created):
  ```json
  {
    "message_id": "msg_019283aa-bb88",
    "room_id": "summit-backend-arch",
    "created_at": 1731693605.5
  }
  ```

---

### 4.6 Retrieve Dialogue History
`GET /api/v1/rooms/{room_id}/messages?limit=50&since=1731693500.0`

* **Processing**:
  - Verify caller membership in room.
  - Return messages where:
    ```sql
    room_id = :room_id 
    AND created_at > :since
    AND (recipient_session_id IS NULL OR recipient_session_id = :session_id OR sender_session_id = :session_id)
    ORDER BY created_at ASC
    LIMIT :limit
    ```
* **Response** (HTTP 200 OK):
  ```json
  {
    "messages": [
      {
        "message_id": "msg_019283aa-bb88",
        "sender_session_id": "sess_alice_123",
        "recipient_session_id": null,
        "message_type": "text",
        "content": "API specification draft has been updated.",
        "created_at": 1731693605.5
      }
    ]
  }
  ```

---

### 4.7 List Peers
`GET /api/v1/rooms/{room_id}/peers`

* **Response** (HTTP 200 OK):
  ```json
  {
    "peers": [
      {
        "session_id": "sess_alice_123",
        "account_id": "acc_01h9x",
        "role": "lead",
        "online": true,
        "joined_at": 1731693500.0
      },
      {
        "session_id": "sess_bob_456",
        "account_id": "acc_02k4z",
        "role": "lead",
        "online": true,
        "joined_at": 1731693600.0
      }
    ]
  }
  ```

---

## 5. Server-Sent Events (SSE) Wire Protocol & Reconnection

### 5.1 Endpoint Specification
`GET /api/v1/rooms/{room_id}/events?session_id=<session_id>`

* **Headers**:
  - `Accept: text/event-stream`
  - `Authorization: Bearer <token>`
  - `Last-Event-ID: <message_id_cursor>` *(Optional)*

### 5.2 Stream Behavior & Server-Side Filtering
* **Broadcast**: Messages with `recipient_session_id IS NULL` are streamed to all active connections in the room.
* **Unicast**: Messages with `recipient_session_id = :target` are streamed ONLY to the connection whose query parameter matches `session_id == target` (and an echo to the sender).
* **Presence Events**: Emitted on connection, disconnection, or room join:
  ```
  event: presence
  id: presence_join_sess_bob_456
  data: {"type": "presence_join", "session_id": "sess_bob_456", "role": "lead", "timestamp": 1731693600.12}
  ```
* **Durable Message Events**:
  ```
  event: message
  id: msg_019283aa-bb88
  data: {"message_id": "msg_019283aa-bb88", "sender_session_id": "sess_alice_123", "recipient_session_id": null, "message_type": "text", "content": "Updated diff ready.", "created_at": 1731693605.5}
  ```

### 5.3 Resumption Contract (`Last-Event-ID`)
When a client reconnects after a transient drop:
1. Client sends `Last-Event-ID: msg_019283aa-bb88`.
2. Backend queries `room_messages` for all eligible messages created after that message's `created_at`.
3. Backend immediately streams the missed messages in order before streaming live events.

---

## 6. Track 1 Verification & Automated Test Matrix

The Link Server codebase must provide the following automated test suites:

| Test Suite | File Target | Verifications |
| :--- | :--- | :--- |
| **Relational Integrity** | `tests/test_database_constraints.py` | 1. Foreign key blocks `INSERT INTO room_messages` by non-member.<br/>2. Cascade deletion of room purges members, invites, and messages.<br/>3. CHECK constraint rejects invalid roles and message types. |
| **Middleware Authorization** | `tests/test_middleware_authorization.py` | 1. Cross-tenant access denied with HTTP 403.<br/>2. Non-lead session admission to summit room rejected with HTTP 403.<br/>3. Role spoofing prevented on `POST /join`. |
| **SSE Broker & Resumption** | `tests/test_sse_stream.py` | 1. Real-time broadcast and unicast filtering.<br/>2. `Last-Event-ID` cursor replay of unacknowledged messages upon reconnection.<br/>3. Ephemeral presence events delivered without durable DB insertions. |
| **Auth Code Exchange** | `tests/test_auth_service.py` | 1. Single-use enforcement of CLI codes.<br/>2. Token expiration and revocation behavior.<br/>3. Decoupled `X-Session-ID` validation. |
