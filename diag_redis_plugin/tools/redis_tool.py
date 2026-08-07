"""Redis 常用命令查询工具 — 纯文本返回，无外部依赖。

为需要快速查 Redis 命令语法的场景提供离线参考。
"""

from devai.tools.registry import registry, tool_ok, tool_error

# 常用命令参考表
_COMMANDS = {
    "set": {"usage": "SET key value [NX|XX] [EX seconds]", "desc": "设置键值，EX/NX 可选"},
    "get": {"usage": "GET key", "desc": "获取键值"},
    "incr": {"usage": "INCR key", "desc": "原子自增（计数器）"},
    "expire": {"usage": "EXPIRE key seconds", "desc": "设置过期时间"},
    "ttl": {"usage": "TTL key", "desc": "查看剩余存活时间（-1 永久 -2 不存在）"},
    "hset": {"usage": "HSET key field value", "desc": "Hash 设字段"},
    "hgetall": {"usage": "HGETALL key", "desc": "Hash 取全部字段"},
    "lpush": {"usage": "LPUSH key value [value...]", "desc": "List 左推"},
    "rpop": {"usage": "RPOP key", "desc": "List 右弹（队列消费）"},
    "sadd": {"usage": "SADD key member [member...]", "desc": "Set 添加成员"},
    "sinter": {"usage": "SINTER key1 key2", "desc": "Set 交集（共同关注）"},
    "zadd": {"usage": "ZADD key score member", "desc": "Sorted Set 加带分成员"},
    "zrange": {"usage": "ZRANGE key start stop [WITHSCORES]", "desc": "Sorted Set 范围（排行榜）"},
    "multi": {"usage": "MULTI ... EXEC", "desc": "事务（弱，无回滚）"},
    "pipeline": {"usage": "pipe = r.pipeline(); pipe.set(...); pipe.execute()", "desc": "批量发送减少 RTT"},
    "del": {"usage": "DEL key", "desc": "删除键"},
}


def redis_command_ref(args: dict) -> dict:
    """查询 Redis 命令语法。不给 command 时返回全部常用命令。

    Args:
        command: 命令名（set/get/incr/expire/ttl/hset/hgetall/lpush/rpop/sadd/sinter/zadd/zrange/multi/pipeline/del）
    """
    try:
        name = (args.get("command") or "").strip().lower()
        if not name:
            return tool_ok(
                command_count=len(_COMMANDS),
                commands=[_COMMANDS[k] | {"command": k} for k in sorted(_COMMANDS)],
            )
        if name not in _COMMANDS:
            return tool_error(f"未知命令: {name}，可用: {', '.join(sorted(_COMMANDS))}")
        return tool_ok(**{"command": name, **_COMMANDS[name]})
    except Exception as e:
        return tool_error(f"查询失败: {e}")


registry.register(
    "redis_command_ref",
    "plugin",
    {
        "name": "redis_command_ref",
        "description": (
            "查询 Redis 命令语法（离线参考表）。\n"
            "不给 command 时返回全部常用命令。\n"
            "参数：\n"
            "- `command`: 命令名，如 set/get/incr/expire/ttl/hset/lpush/zadd/multi/pipeline"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Redis 命令名（可选，缺省返回全部）",
                },
            },
        },
    },
    redis_command_ref,
    description="查询 Redis 命令语法",
)
