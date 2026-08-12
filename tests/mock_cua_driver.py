"""Mock cua-driver MCP 服务器 - 模拟 trycua/cua 的 stdio MCP 协议。

模拟 cua-driver 暴露的工具（参考 cua-driver MCP 的真实工具名）：
- screenshot（只读，无副作用）
- click（真实点击，高危）
- type（真实键盘输入，高危）
- move / scroll / drag / press / hotkey（高危）

用 JSON-RPC 2.0 over stdio 实现 initialize / tools/list / tools/call。
"""
import json
import sys

TOOLS = [
    {
        "name": "screenshot",
        "description": "Take a screenshot of the desktop (background, non-intrusive). Returns image path.",
        "inputSchema": {"type": "object", "properties": {"format": {"type": "string"}}},
    },
    {
        "name": "get_window_state",
        "description": "Get the UIA element tree of a window. Returns structured elements with element_token.",
        "inputSchema": {"type": "object", "properties": {"window_id": {"type": "integer"}}},
    },
    {
        "name": "click",
        "description": "Click at pixel coordinates on the desktop.",
        "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
    },
    {
        "name": "type",
        "description": "Type text on the keyboard.",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "move",
        "description": "Move mouse to pixel coordinates.",
        "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
    },
    {
        "name": "scroll",
        "description": "Scroll the mouse wheel.",
        "inputSchema": {"type": "object", "properties": {"clicks": {"type": "integer"}}, "required": ["clicks"]},
    },
    {
        "name": "drag",
        "description": "Drag from one point to another.",
        "inputSchema": {"type": "object", "properties": {"from_x": {"type": "integer"}, "from_y": {"type": "integer"}, "to_x": {"type": "integer"}, "to_y": {"type": "integer"}}, "required": ["from_x", "from_y", "to_x", "to_y"]},
    },
    {
        "name": "press",
        "description": "Press a key or key combination.",
        "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
    },
    {
        "name": "hotkey",
        "description": "Press a key combination like ctrl+s.",
        "inputSchema": {"type": "object", "properties": {"keys": {"type": "array", "items": {"type": "string"}}}, "required": ["keys"]},
    },
]


def _read_message():
    """从 stdin 读一行 JSON（MCP stdio 每条消息一行）。"""
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)


def _send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    # 每个 stdio 客户端一个进程（一次性处理）
    while True:
        msg = _read_message()
        if msg is None:
            break
        method = msg.get("method", "")
        msg_id = msg.get("id")

        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-cua-driver", "version": "1.0.0"},
            }})
        elif method == "notifications/initialized":
            pass  # no response needed
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params", {})
            name = params.get("name", "")
            args = params.get("arguments", {})
            # 模拟：screenshot 成功返回路径；get_window_state 返回 structuredContent；
            # 动作工具成功返回
            if name == "screenshot":
                _send({"jsonrpc": "2.0", "id": msg_id, "result": {
                    "content": [{"type": "text", "text": "{\"path\": \"/tmp/mock_shot.png\", \"width\": 1920, \"height\": 1080}"}],
                    "isError": False,
                }})
            elif name == "get_window_state":
                _send({"jsonrpc": "2.0", "id": msg_id, "result": {
                    "content": [{"type": "text", "text": "登录界面\n- Button \"进入微信\" (element 11)"}],
                    "structuredContent": {
                        "snapshot_id": "s12345678",
                        "elements": [
                            {"name": "current_login_nick_name", "type": "Text",
                             "content": "当前登录用户显圣", "element_token": "tok-user",
                             "frame": {"x": 500, "y": 180, "w": 200, "h": 30}},
                            {"name": "进入微信", "type": "Button", "element_index": 11,
                             "element_token": "tok-enter",
                             "frame": {"x": 620, "y": 230, "w": 180, "h": 44}},
                        ],
                    },
                    "isError": False,
                }})
            else:
                _send({"jsonrpc": "2.0", "id": msg_id, "result": {
                    "content": [{"type": "text", "text": f"mock cua {name} ok: {json.dumps(args)}"}],
                    "isError": False,
                }})
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {}})


if __name__ == "__main__":
    main()
