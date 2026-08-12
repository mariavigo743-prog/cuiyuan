"""MCP (Model Context Protocol) 客户端。

参考 Hermes tools/mcp_tool.py。

管理 MCP 服务器连接和工具发现。支持 stdio 和 HTTP 传输。
"""

import asyncio
import json
import logging
import os
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# MCP 协议 JSON-RPC 版本
MCP_JSONRPC = "2.0"

# 连接/通信超时
CONNECT_TIMEOUT = 30.0   # 秒
CALL_TIMEOUT = 120.0     # 秒


class MCPClientError(Exception):
    """MCP 客户端错误。"""


class MCPServerConnection:
    """单个 MCP 服务器的连接封装。

    支持两种传输层:
      - stdio: 启动子进程并通过 stdin/stdout 通信
      - http (sse): 通过 HTTP/SSE 与远程服务器通信 (暂未实现 sse，保留 stub)
    """

    def __init__(self, name: str, config: dict) -> None:
        self.name = name
        self.config = config
        self._process: Optional[subprocess.Popen] = None
        self._tools: List[dict] = []
        self._connected = False
        self._request_id = 0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def tools(self) -> List[dict]:
        return list(self._tools)

    async def connect(self) -> None:
        """建立与 MCP 服务器的连接。"""
        transport = self.config.get("transport", "stdio")

        if transport == "stdio":
            await self._connect_stdio()
        elif transport in ("http", "sse"):
            await self._connect_http()
        else:
            raise MCPClientError(
                f"Unsupported transport: {transport!r} for server {self.name!r}"
            )

        self._connected = True

        # 初始化握手: initialize -> initialized notification
        await self._initialize()

        # 发现工具: tools/list
        self._tools = await self._list_tools()
        logger.info(
            "MCP server %r: discovered %d tools", self.name, len(self._tools)
        )

    async def disconnect(self) -> None:
        """断开连接并清理资源。"""
        self._connected = False
        if self._process is not None:
            try:
                self._process.terminate()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
            except (ProcessLookupError, OSError):
                pass
            self._process = None
            logger.debug("MCP server %r: disconnected", self.name)
        # HTTP 断开 (stub)
        self._tools.clear()

    # ------------------------------------------------------------------
    # stdio transport
    # ------------------------------------------------------------------

    async def _connect_stdio(self) -> None:
        """启动 stdio 子进程。"""
        command = self.config.get("command")
        args = self.config.get("args", [])
        env_extra = self.config.get("env", {})

        if not command:
            raise MCPClientError(
                f"Missing 'command' in config for stdio server {self.name!r}"
            )

        merged_env = os.environ.copy()
        merged_env.update(env_extra)

        # Windows 下 .cmd/.bat（如 npx.cmd）不能直接被 Popen 执行，
        # 需用 cmd /c 包裹。检测平台 + 命令扩展名。
        cmd_argv = [command, *args]
        if os.name == "nt" and command.lower().endswith((".cmd", ".bat")):
            cmd_argv = ["cmd", "/c", *cmd_argv]

        try:
            self._process = subprocess.Popen(
                cmd_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=merged_env,
                text=False,  # 二进制模式; 手动编码
            )
        except FileNotFoundError as exc:
            raise MCPClientError(
                f"Command not found for MCP server {self.name!r}: {command}"
            ) from exc
        except Exception as exc:
            raise MCPClientError(
                f"Failed to start MCP server {self.name!r}: {exc}"
            ) from exc

        logger.debug(
            "MCP server %r: started stdio process (pid=%d)",
            self.name,
            self._process.pid,
        )

    async def _connect_http(self) -> None:
        """HTTP/SSE 传输 (stub — 后续版本完整实现)。"""
        url = self.config.get("url", "")
        if not url:
            raise MCPClientError(
                f"Missing 'url' in config for HTTP server {self.name!r}"
            )
        # HTTP 传输不需要子进程
        logger.debug("MCP server %r: using HTTP transport (url=%s)", self.name, url)

    # ------------------------------------------------------------------
    # JSON-RPC messaging
    # ------------------------------------------------------------------

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _make_request(self, method: str, params: dict = None) -> bytes:
        """构建 JSON-RPC 请求字节。"""
        req = {
            "jsonrpc": MCP_JSONRPC,
            "id": self._next_id(),
            "method": method,
        }
        if params:
            req["params"] = params
        return (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")

    def _make_notification(self, method: str, params: dict = None) -> bytes:
        """构建 JSON-RPC 通知 (无 id)。"""
        msg = {
            "jsonrpc": MCP_JSONRPC,
            "method": method,
        }
        if params:
            msg["params"] = params
        return (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")

    async def _send_recv_stdio(
        self, method: str, params: dict = None, timeout: float = 30.0
    ) -> dict:
        """通过 stdio 发送请求并接收响应。"""
        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise MCPClientError(
                f"stdio process not running for server {self.name!r}"
            )

        request_bytes = self._make_request(method, params)

        try:
            self._process.stdin.write(request_bytes)
            self._process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise MCPClientError(
                f"Failed to write to MCP server {self.name!r}: {exc}"
            ) from exc

        # 异步等待响应
        loop = asyncio.get_event_loop()
        try:
            line_bytes = await asyncio.wait_for(
                loop.run_in_executor(None, self._process.stdout.readline),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            raise MCPClientError(
                f"MCP server {self.name!r}: request {method!r} timed out "
                f"after {timeout}s"
            )

        if not line_bytes:
            # EOF — 进程已退出
            rc = self._process.poll()
            raise MCPClientError(
                f"MCP server {self.name!r}: unexpected EOF "
                f"(process exit code: {rc})"
            )

        try:
            response = json.loads(line_bytes.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise MCPClientError(
                f"MCP server {self.name!r}: invalid JSON response: {exc}"
            ) from exc

        if "error" in response:
            err = response["error"]
            raise MCPClientError(
                f"MCP server {self.name!r}: error {err.get('code', '?')}: "
                f"{err.get('message', 'unknown error')}"
            )

        return response

    async def _send_recv_http(
        self, method: str, params: dict = None, timeout: float = 30.0
    ) -> dict:
        """HTTP 传输的请求/响应 (stub)。"""
        raise MCPClientError(
            f"HTTP transport not yet implemented for server {self.name!r}"
        )

    async def _send_recv(
        self, method: str, params: dict = None, timeout: float = 30.0
    ) -> dict:
        """根据当前传输层路由发送/接收。"""
        transport = self.config.get("transport", "stdio")
        if transport == "stdio":
            return await self._send_recv_stdio(method, params, timeout)
        elif transport in ("http", "sse"):
            return await self._send_recv_http(method, params, timeout)
        else:
            raise MCPClientError(f"Unknown transport: {transport!r}")

    # ------------------------------------------------------------------
    # Protocol operations
    # ------------------------------------------------------------------

    async def _initialize(self) -> None:
        """发送 initialize 请求和 initialized 通知。"""
        params = {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {
                "name": "devai-agent",
                "version": "0.1.0",
            },
        }

        try:
            await self._send_recv("initialize", params, timeout=CONNECT_TIMEOUT)
        except MCPClientError as exc:
            logger.error(
                "MCP server %r: initialize failed: %s", self.name, exc
            )
            raise

        # 发送 initialized 通知
        if self._process and self._process.stdin:
            try:
                notif = self._make_notification("initialized")
                self._process.stdin.write(notif)
                self._process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                logger.warning(
                    "MCP server %r: failed to send initialized notification: %s",
                    self.name,
                    exc,
                )

    async def _list_tools(self) -> List[dict]:
        """获取 tools/list 响应。"""
        try:
            response = await self._send_recv("tools/list", timeout=30.0)
        except MCPClientError as exc:
            logger.error(
                "MCP server %r: tools/list failed: %s", self.name, exc
            )
            return []
        return response.get("result", {}).get("tools", [])

    async def call_tool(self, tool_name: str, arguments: dict = None) -> dict:
        """调用 MCP 工具并返回结果。

        Args:
            tool_name: 工具名称 (不含服务器前缀)。
            arguments: 工具参数。

        Returns:
            工具执行结果。
        """
        params = {
            "name": tool_name,
            "arguments": arguments or {},
        }
        try:
            response = await self._send_recv(
                "tools/call", params, timeout=CALL_TIMEOUT
            )
        except MCPClientError as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
            }
        return response.get("result", {})


class MCPClient:
    """管理多个 MCP 服务器连接和工具发现。

    用法::

        servers_config = {
            "filesystem": {
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
            },
            "remote": {
                "transport": "http",
                "url": "https://example.com/mcp",
            },
        }
        client = MCPClient(servers_config)
        await client.connect_all()
        tools = client.get_tool_definitions()
        result = await client.call_tool("filesystem.read_file", {"path": "/foo.txt"})
        await client.disconnect_all()
    """

    def __init__(self, servers_config: dict) -> None:
        """
        Args:
            servers_config: 服务器名称到配置的映射。
                每个配置需包含:
                - transport: "stdio" 或 "http"/"sse"
                - stdio: command, args, env (可选)
                - http: url, headers (可选)
        """
        self._servers: Dict[str, MCPServerConnection] = {}
        self._tool_map: Dict[str, Tuple[str, dict]] = {}
        # tool_map: full_tool_name -> (server_name, tool_definition)

        for name, cfg in servers_config.items():
            self._servers[name] = MCPServerConnection(name, cfg)

    async def connect_all(self) -> None:
        """并行连接所有 MCP 服务器。"""
        if not self._servers:
            logger.info("No MCP servers configured")
            return

        tasks = []
        for name, conn in self._servers.items():
            tasks.append(self._connect_one(name, conn))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, (name,) in enumerate(
            (n,) for n in self._servers
        ):
            # 实际处理 gather 结果
            pass

        # 重新遍历处理结果
        for (name, conn), result in zip(self._servers.items(), results):
            if isinstance(result, Exception):
                logger.error(
                    "MCP server %r: connection failed: %s", name, result
                )
            else:
                # 索引工具
                for tool_def in conn.tools:
                    tool_name = tool_def.get("name", "")
                    if tool_name:
                        full_name = f"{name}.{tool_name}"
                        self._tool_map[full_name] = (name, tool_def)

        connected = sum(1 for c in self._servers.values() if c.connected)
        total_tools = len(self._tool_map)
        logger.info(
            "MCP: %d/%d servers connected, %d tools discovered",
            connected,
            len(self._servers),
            total_tools,
        )

    async def _connect_one(self, name: str, conn: MCPServerConnection) -> None:
        """连接单个服务器 (供 gather 使用)。"""
        try:
            await conn.connect()
            logger.info("MCP server %r: connected (%d tools)", name, len(conn.tools))
        except Exception as exc:
            logger.exception("MCP server %r: connection failed", name)
            raise

    async def disconnect_all(self) -> None:
        """断开所有 MCP 服务器连接。"""
        for name, conn in self._servers.items():
            try:
                await conn.disconnect()
            except Exception:
                logger.exception("Error disconnecting MCP server %r", name)
        self._tool_map.clear()
        logger.info("MCP: all servers disconnected")

    def get_tool_definitions(self) -> List[dict]:
        """返回所有发现的 MCP 工具的 OpenAI-compatible 定义列表。

        每个工具名称前加服务器名前缀以区分来源，用双下划线连接
        "server__tool"（OpenAI 要求函数名只含 ``[a-zA-Z0-9_-]``，
        点号会导致 API 拒绝）。call_tool 会反向解析回 server.tool。

        Returns:
            OpenAI function definitions 列表。
        """
        definitions: List[dict] = []
        for full_name, (server_name, tool_def) in self._tool_map.items():
            # 适配为 OpenAI function 格式
            input_schema = tool_def.get("inputSchema", {})
            # server.tool -> server__tool（兼容 OpenAI 函数名规范）
            display_name = full_name.replace(".", "__")
            definition = {
                "type": "function",
                "function": {
                    "name": display_name,
                    "description": tool_def.get("description", f"MCP tool: {full_name}"),
                    "parameters": input_schema,
                },
            }
            definitions.append(definition)
        return definitions

    @staticmethod
    def _compact_structured(obj: Any, _depth: int = 0) -> str:
        """序列化 structuredContent，保留结构但截断超长字段。

        cua-driver 的 get_window_state 会返回 elements 数组（含 element_token /
        frame / snapshot_id），但可能混入 base64 截图等超长字段。这里：
        - 保留 dict 的 key / 数组结构
        - 超长字符串（如 base64 图片）截断为 `{长度} chars`
        - 深层嵌套（防御循环引用）截断
        """
        _MAX_STR = 400
        _MAX_DEPTH = 6

        if _depth > _MAX_DEPTH:
            return "…"
        if isinstance(obj, str):
            return obj if len(obj) <= _MAX_STR else f"<{len(obj)} chars: {obj[:_MAX_STR]}…>"
        if isinstance(obj, dict):
            items = [f"{k}: {MCPClient._compact_structured(v, _depth + 1)}" for k, v in obj.items()]
            return "{" + ", ".join(items) + "}"
        if isinstance(obj, list):
            if len(obj) > 40:
                head = obj[:40]
                return "[" + ", ".join(MCPClient._compact_structured(v, _depth + 1) for v in head) + f", …({len(obj)} total)]"
            return "[" + ", ".join(MCPClient._compact_structured(v, _depth + 1) for v in obj) + "]"
        return str(obj)

    async def call_tool(self, full_name: str, args: dict = None) -> str:
        """调用 MCP 工具并返回文本结果。

        Args:
            full_name: 完整的工具名称。支持两种格式：
                - "server.tool"（内部标准，tool_map 的 key）
                - "server__tool"（LLM 看到的，OpenAI 函数名规范）
            args: 工具参数字典。

        Returns:
            工具输出的文本表示。
        """
        # 反向解析：server__tool -> server.tool（LLM 调用时传双下划线格式）
        if "__" in full_name:
            canonical = full_name.replace("__", ".")
        else:
            canonical = full_name

        if canonical not in self._tool_map:
            available = ", ".join(sorted(self._tool_map.keys())) or "(none)"
            return (
                f"MCP tool {full_name!r} not found. "
                f"Available tools: [{available}]"
            )

        server_name, _tool_def = self._tool_map[canonical]
        # 提取不带服务器前缀的工具名
        tool_name = canonical[len(server_name) + 1:]  # +1 跳过 "."

        conn = self._servers.get(server_name)
        if conn is None or not conn.connected:
            return f"MCP server {server_name!r} is not connected"

        try:
            result = await conn.call_tool(tool_name, args)
        except Exception as exc:
            logger.exception("MCP tool call %r failed", full_name)
            return f"Error calling MCP tool {full_name!r}: {exc}"

        # 提取文本内容
        if result.get("isError"):
            prefix = "[MCP Error] "
        else:
            prefix = ""

        content_items = result.get("content", [])
        parts = []
        if content_items:
            for item in content_items:
                if item.get("type") == "text":
                    parts.append(item.get("text", ""))
                elif item.get("type") == "resource":
                    # 针对资源类型，返回 URI 和 mimeType
                    uri = item.get("uri", "?")
                    text = item.get("text", "")
                    mime = item.get("mimeType", "application/octet-stream")
                    parts.append(f"[Resource: {uri} ({mime})]\n{text}")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))

        # 关键修复：MCP spec 规定服务器的结构化数据在 result["structuredContent"]。
        # 之前只提取 content[].text，导致 cua-driver 的 get_window_state 返回的
        # element_token / snapshot_id / frame 被剥掉 → LLM 拿不到元素令牌，
        # 只能猜像素坐标点击（多次失败）。
        # 现在把 structuredContent 序列化追加，LLM 可用 element 方式精准点击。
        structured = result.get("structuredContent")
        if structured is not None:
            # 控制大小：只保留必要字段，避免超大 base64/图片撑爆上下文
            # 注意：_compact_structured 是类静态方法，须用 MCPClient. 前缀，
            # 否则 NameError 被下方 except 吞掉 → structuredContent 静默丢失。
            try:
                parts.append(
                    "\n[structuredContent]\n" + MCPClient._compact_structured(structured)
                )
            except Exception:
                logger.debug("序列化 structuredContent 失败", exc_info=True)

        if not parts:
            return f"{prefix}(no content)"
        return prefix + "\n".join(parts)

    @property
    def server_names(self) -> List[str]:
        """已配置的服务器名称列表。"""
        return list(self._servers.keys())

    @property
    def tool_count(self) -> int:
        """已发现的总工具数。"""
        return len(self._tool_map)
