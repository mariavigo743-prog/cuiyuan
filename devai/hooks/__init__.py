"""DevAI 钩子系统。

事件驱动的扩展点：在 Agent / Chat 生命周期事件触发时执行预定义动作。

事件:
- ``chat.start`` — 收到用户消息
- ``chat.end`` — 对话完成
- ``tool.call`` — 工具调用
- ``agent.start`` — Agent 会话开始
- ``agent.end`` — Agent 会话结束

动作:
- ``log`` — 追加到日志文件
- ``webhook`` — POST 到远程 URL
- ``command`` — 执行 shell 命令

钩子存储在 ``<devai_home>/hooks.json``，通过 API 管理（前端可配置）。
"""
