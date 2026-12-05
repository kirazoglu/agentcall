"""Helpers that talk to the gateway with the official MCP Python SDK client."""
from __future__ import annotations

import contextlib
import json

import httpx2
from mcp import Client
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


class ToolFailed(Exception):
    def __init__(self, text: str):
        super().__init__(text)
        self.text = text
        try:
            self.data = json.loads(text[text.index("{"):])
        except Exception:
            self.data = {"message": text}


@contextlib.asynccontextmanager
async def mcp_client(base: str, token: str, mode: str = "auto"):
    """mode='auto' negotiates the newest protocol (2026-07-28); mode='legacy' uses the initialize handshake."""
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as hc:
        if mode == "legacy":
            async with streamable_http_client(f"{base}/mcp", http_client=hc) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    yield Wrapper(s)
        else:
            async with Client(streamable_http_client(f"{base}/mcp", http_client=hc)) as c:
                yield Wrapper(c)


class Wrapper:
    def __init__(self, inner):
        self.inner = inner

    async def tools(self) -> list:
        res = await self.inner.list_tools()
        return res.tools

    async def call(self, _tool: str, **args) -> dict:
        res = await self.inner.call_tool(_tool, args)
        text = "".join(getattr(c, "text", "") for c in res.content)
        if res.is_error:
            raise ToolFailed(text)
        return json.loads(text) if text else (res.structured_content or {})

    async def raw(self, _tool: str, **args):
        return await self.inner.call_tool(_tool, args)
