#!/usr/bin/env python3
"""测试专用：最小 stdio MCP echo 服务（仅标准库）。

供 ``scripts/verify_mcp_transports.py`` 与自动化测试使用；不是生产运行时依赖。
每次收到的 JSON-RPC 方法会追加到 ``--log`` 指定的 JSONL 文件，便于核对
initialize / notifications/initialized / tools/list / tools/call 与参数回显。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"


def _log(path: Path | None, entry: dict[str, Any]) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default="")
    args = parser.parse_args()
    log_path = Path(args.log) if args.log else None
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        _log(
            log_path,
            {
                "server": "stdio",
                "method": method,
                "tool": params.get("name") if method == "tools/call" else "",
                "arguments": params.get("arguments") if method == "tools/call" else None,
            },
        )
        if method == "initialize":
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "coda-verify-stdio", "version": "1.0"},
                },
            }
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "tools": [
                        {
                            "name": "echo",
                            "description": "只读回显文本",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"],
                            },
                        }
                    ]
                },
            }
        elif method == "tools/call":
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            name = params.get("name")
            if name != "echo":
                response = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32602, "message": "unknown tool"},
                }
            else:
                response = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": f"echo:{arguments.get('text', '')}"}
                        ]
                    },
                }
        elif request_id is not None:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": "Method not found"},
            }
        else:
            continue
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
