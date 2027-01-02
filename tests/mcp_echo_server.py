"""测试用最小 stdio MCP server(标准库实现,仅用于 tests/test_features.py)。

支持 initialize / tools/list / tools/call;工具:ping(message) -> "pong: <message>"。
"""

import json
import sys
import time


def reply(request_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        method = message.get("method")
        request_id = message.get("id")
        if request_id is None:
            continue  # notification
        if method == "initialize":
            reply(
                request_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "echo", "version": "0.1.0"},
                },
            )
        elif method == "tools/list":
            reply(
                request_id,
                {
                    "tools": [
                        {
                            "name": "ping",
                            "description": "Echo a message back",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "message": {"type": "string", "description": "Text to echo"}
                                },
                                "required": ["message"],
                            },
                        },
                        {
                            "name": "slow",
                            "description": "Sleep then reply (timeout test)",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                    ]
                },
            )
        elif method == "tools/call":
            params = message.get("params") or {}
            arguments = params.get("arguments") or {}
            if params.get("name") == "ping":
                reply(
                    request_id,
                    {
                        "content": [
                            {"type": "text", "text": f"pong: {arguments.get('message', '')}"}
                        ]
                    },
                )
            elif params.get("name") == "slow":
                time.sleep(0.5)
                reply(request_id, {"content": [{"type": "text", "text": "slow-done"}]})
            else:
                reply(request_id, {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]})
        else:
            sys.stdout.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "method not found"},
                    }
                )
                + "\n"
            )
            sys.stdout.flush()


if __name__ == "__main__":
    main()
