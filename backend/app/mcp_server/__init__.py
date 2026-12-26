"""Coda 对外 MCP Server（入站 MCP，独立旁路域）。

与 ``runtime/mcp.py``（出站 MCP，Coda 作为 Client）职责完全分离：
本域负责把 Coda 的智能体 / 协作 / 观测能力以标准 MCP Server 形态暴露给外部客户端。
"""
from __future__ import annotations

__all__: list[str] = []
