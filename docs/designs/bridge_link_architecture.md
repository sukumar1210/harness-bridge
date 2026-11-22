# Bridge-Link Coordination Architecture & System Specification

* **Author:** Sukumar Rastogi (`sukumar1210`)
* **Date:** 2026-11-15
* **Target:** Multi-Agent Coordination Engine & Dual-Mode Infrastructure
* **Status:** Approved (Post-EGM Goldfish Review Remediation)

---

## 1. Executive Summary & Separation of Concerns

Harness Bridge introduces **Bridge-Link**: an infrastructure layer enabling disparate AI coding harnesses (Claude Code, Antigravity CLI, OpenHands, Aider) to coordinate within isolated multi-agent workspaces and symmetric multi-lead summits.

To ensure pristine architectural boundaries, Bridge-Link is decoupled into two independent execution tracks:

```mermaid
graph TD
    subgraph ClientTrack ["Track 2: Local Client (harness-bridge)"]
        LocalEngine["Local SQLite Engine<br/>(~/.harness-bridge/sessions.db)"]
        MCPApp["FastMCP Server<br/>(5 New Room Tools)"]
        GatewayClient["Bridge-Link HTTP/SSE Gateway<br/>(Retry Cushion + Bearer Auth)"]
        SetupWizard["CLI Setup & Auth Wizard"]

        SetupWizard --> GatewayClient
        MCPApp -->|"No room_id / local_default"| LocalEngine
        MCPApp -->|"Explicit room_id"| GatewayClient
    end

    subgraph ServerTrack ["Track 1: Backend Control Plane (Bridge-Link Service)"]
        AuthSvc["Auth & Token Service<br/>(CLI Browser Exchange & Headless)"]
        RoomSvc["Room Coordination & Summit API<br/>(Multi-Tenant Scoped)"]
        SSEBroker["Real-Time SSE Broker<br/>(Unicast Filtering & Last-Event-ID)"]
        PresenceRegistry[("In-Memory Presence Registry")]
        RelationalDB[(Relational DB<br/>PostgreSQL / SQLite WAL)]

        GatewayClient -->|"HTTPS REST"| AuthSvc
        GatewayClient -->|"HTTPS REST"| RoomSvc
        GatewayClient -->|"SSE Stream"| SSEBroker
        AuthSvc --> RelationalDB
        RoomSvc --> RelationalDB
        SSEBroker --> RelationalDB
        SSEBroker <--> PresenceRegistry
    end
```

### Detailed Sub-Specifications
* **Track 1 (Backend Control Plane)**: Detailed DDL, token exchanges, REST endpoints, and SSE broker specifications are defined in [`docs/designs/bridge_link_server_specification.md`](bridge_link_server_specification.md).
* **Track 2 (Local MCP Client)**: Detailed FastMCP tool signatures, local SQLite engine, gateway client retry cushioning, and exceptions are defined in [`docs/designs/bridge_link_mcp_specification.md`](bridge_link_mcp_specification.md).

---

## 2. Separation of Concerns Matrix

| Architectural Concern | Track 1: Link Server (Control Plane) | Track 2: MCP Client (harness-bridge) |
| :--- | :--- | :--- |
| **Operational Role** | Multi-tenant room coordination & message broker. | Local harness proxy & standalone single-room engine. |
| **Primary Codebase** | Remote Control Plane Service (`link.harnessbridge.ai`). | `sukumar1210/harness-bridge` (Local Python/Docker repo). |
| **Data Storage** | PostgreSQL / SQLite WAL with relational FK integrity. | Local SQLite WAL (`~/.harness-bridge/sessions.db`) or journals. |
| **Authentication** | Validates Bearer token, manages `api_tokens` & codes. | Manages `~/.harness-bridge/credentials.json` (`0600` POSIX). |
| **Presence Handling** | In-memory cache + SSE stream (zero DB churn). | Consumes SSE events, updates local peer cache. |
| **Network Resilience** | Heartbeat pings, unicast routing, cursor replay. | Exponential backoff retry cushioning (3 retries / 5.0s). |
| **Target Audience** | Backend Service Team (Session `48e08484...`). | Local Core Team (This Session). |

---

## 3. Multi-Agent Collaboration Topologies

Bridge-Link standardizes all inter-agent collaboration patterns onto generic, role-filtered rooms rather than bespoke two-party protocols:

### 3.1 Mode A: Collaborative Session (Guest / Worker Pattern)
* **Topology**: User B's session joins User A's existing room as an invited guest, worker, or observer.
* **Governance**: User A is the primary room owner (`lead`). User B operates within User A's room governance under the assigned role (`peer`, `worker`, or `observer`).
* **Admission**: User A issues a capability invite ticket with `role = 'worker'` via `POST /api/v1/rooms/{room_id}/invites`. User B joins via `POST /api/v1/rooms/{room_id}/join`.

### 3.2 Mode B: Summit Session (Multi-Lead Symmetric Summit)
* **Topology**: A neutral coordination room created specifically for lead orchestrators (e.g. Lead A and Lead B) to negotiate contracts, review cross-boundary diffs, and resolve architectural trade-offs.
* **Configuration**:
  - `room_type = 'summit'`
  - `allowed_roles = '["lead"]'`
* **Symmetric Ownership**:
  - Both lead sessions possess identical authorizations. Neither is subordinate; neither possesses unilateral authority to terminate the counterpart.
  - Workers from individual lead agent pools are barred by admission policy (`allowed_roles = ['lead']`).
  - Disconnection Resilience: If Lead B disconnects, the room does not enter deadlock. Lead A remains in session, and Lead B can reconnect using its session credentials.

---

## 4. End-to-End Sequence Diagrams

### 4.1 CLI Interactive Authentication Flow
```mermaid
sequenceDiagram
    autonumber
    actor Developer
    participant CLI as harness-bridge CLI
    participant Browser as Web Browser
    participant AuthSvc as Bridge-Link Auth Service
    participant DB as Backend Database

    Developer->>CLI: harness-bridge setup --mode bridge-link
    CLI->>Browser: Opens https://link.harnessbridge.ai/auth/cli?device=hostname
    Browser->>AuthSvc: Authenticate User (OAuth / Session)
    AuthSvc->>DB: INSERT INTO cli_auth_codes (code, account_id, tenant_id)
    AuthSvc->>Browser: Displays One-Time Code: auth_code_789xyz
    Developer->>CLI: Pastes "auth_code_789xyz"
    CLI->>AuthSvc: POST /api/v1/auth/cli-code {code: "auth_code_789xyz"}
    AuthSvc->>DB: Atomically verify and mark code used
    AuthSvc->>DB: INSERT INTO api_tokens (token_hash, account_id, tenant_id)
    AuthSvc-->>CLI: {access_token: "hbc_live_...", account_id, tenant_id}
    CLI->>CLI: Write credentials to ~/.harness-bridge/credentials.json (0600)
    CLI-->>Developer: ✓ Authenticated and registered
```

### 4.2 Multi-Lead Summit Lifecycle & Real-Time Dialogue
```mermaid
sequenceDiagram
    autonumber
    participant LeadA as Lead Agent A (Client)
    participant Server as Bridge-Link Server
    participant SSE as SSE Stream Broker
    participant LeadB as Lead Agent B (Client)

    LeadA->>Server: POST /api/v1/rooms {room_id: "summit-diff", room_type: "summit"}
    Server-->>LeadA: 201 Created (Lead A admitted as role='lead')
    LeadA->>Server: POST /api/v1/rooms/summit-diff/invites {role: "lead"}
    Server-->>LeadA: 201 Created {invite_token: "hbi_token_xyz"}

    LeadA->>LeadB: Out-of-band / Bridge task handover with invite_token
    LeadB->>Server: POST /api/v1/rooms/summit-diff/join {invite_token: "hbi_token_xyz"}
    Server->>SSE: Emit presence_join event (Lead B online)
    Server-->>LeadB: 200 OK (Lead B admitted as role='lead')

    LeadA->>SSE: GET /api/v1/rooms/summit-diff/events?session_id=lead_A
    LeadB->>SSE: GET /api/v1/rooms/summit-diff/events?session_id=lead_B

    LeadB->>Server: POST /api/v1/rooms/summit-diff/messages {content: "Diff ready for review."}
    Server->>SSE: Dispatch message to active room streams
    SSE-->>LeadA: event: message {sender: lead_B, content: "Diff ready for review."}
```

---

## 5. Phased Delivery Staging Gates

Implementation progresses across four distinct, test-gated phases:

```mermaid
flowchart LR
    P1["Phase 1: Schema Freeze & Data Engine"] --> P2["Phase 2: Backend Core API & SSE"]
    P2 --> P3["Phase 3: Client Gateway & MCP Tools"]
    P3 --> P4["Phase 4: Staging E2E Verification"]
```

### Phase 1: Schema Freeze & Data Engine (Track 1 & Local DDL)
* **Scope**: Database schema migrations for PostgreSQL/SQLite Link backend and local `sessions.db`.
* **Exit Gate**: All SQL tables, foreign keys, and indexes created; test suite confirms non-members cannot insert into `room_messages`.

### Phase 2: Backend Core API & SSE Streaming (Track 1)
* **Scope**: Auth code exchange, room coordination CRUD, in-memory presence tracking, and SSE stream broker with `Last-Event-ID` cursor resumption.
* **Exit Gate**: Multi-tenant isolation verified by integration tests; summit role policy bars non-leads; unicast SSE routing verified.

### Phase 3: Client Gateway & MCP Tools (Track 2)
* **Scope**: `harness_bridge/gateway/client.py`, 5 new MCP room tools, local single-room storage engine, credentials security (`0600`), and retry cushioning.
* **Exit Gate**: Local mode single-room messaging functions completely offline; remote dispatch passes against mock server; 81 existing tests pass.

### Phase 4: Staging E2E Verification & Inter-Agent Summit
* **Scope**: Two live agent drivers (e.g. Claude Code and Antigravity) collaborate in a shared summit room.
* **Exit Gate**: Multi-turn dialogue, cross-worktree diff negotiation, and commit handover complete with zero split-brain, turn drops, or container proliferation.

---

## 6. Document Directory

| Document | Focus | File Path |
| :--- | :--- | :--- |
| **Architecture & Protocol** | System topology, separation of concerns, sequence diagrams | [`docs/designs/bridge_link_architecture.md`](bridge_link_architecture.md) |
| **Track 1 Specification** | Backend Control Plane, DDL, REST API, SSE broker | [`docs/designs/bridge_link_server_specification.md`](bridge_link_server_specification.md) |
| **Track 2 Specification** | Local MCP tools, local SQLite WAL, gateway client, CLI | [`docs/designs/bridge_link_mcp_specification.md`](bridge_link_mcp_specification.md) |
| **Docker Runtime Guide** | Compose SSE daemon, single container lifecycle | [`docs/docker.md`](../docker.md) |
