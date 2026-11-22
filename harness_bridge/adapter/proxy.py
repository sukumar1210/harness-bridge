from __future__ import annotations

import logging
from typing import Any

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

logger = logging.getLogger("harness-bridge.adapter")


class MCPBrokerProxy:
    """Stdio-to-Remote-Broker MCP adapter that exposes broker tools over stdio to local AI agents."""

    def __init__(self, server_url: str = "http://localhost:8000", token: str | None = None) -> None:
        self.server_url = server_url.rstrip("/")
        self.sse_url = f"{self.server_url}/sse"
        self.token = token
        self.app = MCPServer("harness-bridge-adapter")
        self._setup_tools()

    def _get_headers(self) -> dict[str, str]:
        headers = {"User-Agent": "HarnessBridge-Adapter/0.0.1"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _call_broker_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """Forward an MCP tool call to the central remote broker over SSE."""
        async with sse_client(self.sse_url, headers=self._get_headers()) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                response = await session.call_tool(tool_name, arguments=arguments)
                # Unwrap response content
                if response.isError:
                    error_msg = ""
                    for c in response.content:
                        if hasattr(c, "text"):
                            error_msg += c.text + "\n"
                    raise RuntimeError(f"Broker tool error: {error_msg.strip()}")

                # Parse JSON text content if available
                if response.content:
                    import json

                    for c in response.content:
                        if hasattr(c, "text"):
                            try:
                                return json.loads(c.text)
                            except Exception:
                                return c.text
                return response.content

    def _setup_tools(self) -> None:
        """Register proxy tools mirroring all Harness Bridge broker capabilities."""

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        )
        async def bridge_list_harnesses() -> list[dict[str, Any]]:
            """List supported AI agent harnesses and their detection status on the Harness Bridge mesh."""
            return await self._call_broker_tool("bridge_list_harnesses", {})

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            )
        )
        async def bridge_dispatch_task(
            harness: str,
            prompt: str,
            session_id: str | None = None,
            workspace_mode: str = "inherit",
            timeout_seconds: int = 300,
            repo_root: str | None = None,
            detach: bool = False,
        ) -> dict[str, Any]:
            """Dispatch a coding task or conversational turn to a target AI agent harness (e.g. 'claude' or 'agy').
            Use this tool to delegate dev work (feature implementation, bug fixes, refactoring), code and security reviews,
            or technical exploration and architectural prototyping to another agent.
            """
            args = {
                "harness": harness,
                "prompt": prompt,
                "session_id": session_id,
                "workspace_mode": workspace_mode,
                "timeout_seconds": timeout_seconds,
                "repo_root": repo_root,
                "detach": detach,
            }
            return await self._call_broker_tool("bridge_dispatch_task", args)

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        )
        async def bridge_get_session(session_id: str) -> dict[str, Any]:
            """Retrieve the current status, output, diff, and turn count for an active or past session."""
            return await self._call_broker_tool("bridge_get_session", {"session_id": session_id})

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            )
        )
        async def bridge_apply_diff(session_id: str) -> dict[str, Any]:
            """Apply a generated git diff from an isolated worktree session into the primary repository."""
            return await self._call_broker_tool("bridge_apply_diff", {"session_id": session_id})

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        )
        async def bridge_cancel_session(session_id: str) -> dict[str, Any]:
            """Cancel an actively executing task turn or background detached session."""
            return await self._call_broker_tool("bridge_cancel_session", {"session_id": session_id})

        @self.app.tool(
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        )
        async def bridge_close_session(
            session_id: str, cleanup_worktree: bool = True
        ) -> dict[str, Any]:
            """Close an existing session and optionally delete its temporary worktree directory."""
            return await self._call_broker_tool(
                "bridge_close_session",
                {"session_id": session_id, "cleanup_worktree": cleanup_worktree},
            )

    async def run_stdio_async(self) -> None:
        """Run the MCP adapter over stdio for local AI agents."""
        await self.app.run_stdio_async()
