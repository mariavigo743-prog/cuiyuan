---
name: wechat-bot-dev
description: 微信机器人开发实战指南，对比个人号/公众号/企业微信三大平台，涵盖消息处理、Webhook 配置、限流策略、常见踩坑记录
version: 1.0.0
category: software-development
tags: [wechat, bot, 微信, 公众号, 企业微信, webhook, chatbot]
related_skills: [fastapi-dev, api-doc-gen]
metadata:
  hermes:
    tags: [wechat, bot, 微信, 公众号, 企业微信, webhook, chatbot]
---

# 微信机器人开发指南 (WeChat Bot Dev)

## When to Use

当你需要在微信生态中开发自动回复机器人时使用此技能。适用于：客服机器人、消息推送、企业内部通知、公众号菜单交互。

## Instructions

### 1. 平台选择

| 特性 | 个人微信号 | 微信公众号 | 企业微信 |
|------|-----------|-----------|---------|
| 主动发消息 | 有限制（易封号） | 48h 内可回复，模板消息 | 无限制（需可见范围） |
| API 限制 | 非官方，随时可能封 | 官方 API，需认证 | 官方 API，功能最全 |
| 消息类型 | 文本、图片、语音 | 图文、模板、菜单 | 图文、卡片、Markdown |
| 群聊支持 | 有但高危 | 不支持 | 支持群机器人 |
| 适合场景 | 个人小工具 | 对客服务、内容分发 | 企业内部、ISV 应用 |
| 合规性 | 灰色地带 | 合规 | 合规 |
| 开发成本 | 低（wechaty 等 SDK） | 中（需服务号认证） | 中（需企业主体） |

**推荐决策：**
- 对客服务 / 内容营销 → **微信公众号**（服务号）
- 企业内部通知 / DevOps 告警 → **企业微信机器人**
- 个人自动化小工具 → **微信公众号** 或企业微信（避免个人号风控）

### 2. 公众号消息处理架构

```
微信服务器 → POST XML → 你的服务器 /webhook
                          │
                          ├── 验证签名（msg_signature）
                          ├── 解密消息体（AES + EncodingAESKey）
                          ├── 解析 MsgType（text/image/event/...）
                          ├── 业务逻辑处理
                          ├── 组装回复 XML
                          ├── 加密回复
                          └── 返回加密 XML（5 秒内必须响应！）
```

**FastAPI 接收消息示例：**

```python
# app/webhook.py
import hashlib
import time
from fastapi import APIRouter, Request, Query
from fastapi.responses import PlainTextResponse, Response
from lxml import etree  # 微信 XML 解析

router = APIRouter(prefix="/wechat", tags=["微信"])

@router.get("/callback")  # GET：服务器验证
async def verify_server(
    signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
):
    """微信服务器首次配置时的签名验证"""
    token = "your_token_here"
    tmp_list = sorted([token, timestamp, nonce])
    tmp_str = "".join(tmp_list)
    if hashlib.sha1(tmp_str.encode()).hexdigest() == signature:
        return PlainTextResponse(echostr)
    return Response(status_code=403)

@router.post("/callback")  # POST：接收消息
async def receive_message(request: Request):
    """接收微信推送的用户消息。必须在 5 秒内返回，否则微信重试 3 次。"""
    body = await request.body()
    xml_tree = etree.fromstring(body)

    msg_type = xml_tree.findtext("MsgType")
    from_user = xml_tree.findtext("FromUserName")
    to_user = xml_tree.findtext("ToUserName")
    content = xml_tree.findtext("Content", "")

    # 根据消息类型分发
    if msg_type == "text":
        reply_content = await handle_text(content, from_user)
    elif msg_type == "event":
        event_type = xml_tree.findtext("Event")
        reply_content = await handle_event(event_type, from_user)
    else:
        reply_content = "暂不支持该消息类型，请发送文字消息。"

    # 组装回复 XML（注意：To/From 要互换！）
    reply_xml = f"""<xml>
<ToUserName><![CDATA[{from_user}]]></ToUserName>
<FromUserName><![CDATA[{to_user}]]></FromUserName>
<CreateTime>{int(time.time())}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{reply_content}]]></Content>
</xml>"""
    return Response(content=reply_xml, media_type="application/xml")
```

### 3. 消息可靠性保证

```python
import asyncio
from collections import defaultdict

# 1. 排重缓存：微信可能推送同一条消息多次
seen_msg_ids = defaultdict(bool)  # 生产环境用 Redis

async def receive_message(request: Request):
    msg_id = xml_tree.findtext("MsgId")
    if seen_msg_ids.get(msg_id):
        return Response(status_code=200, content="success")  # 已处理，直接返回

    # 标记为已处理
    seen_msg_ids[msg_id] = True

    # 2. 耗时处理异步化：先返回空串让微信停止重试
    if need_long_processing(body):
        asyncio.create_task(process_async(body, reply_func))
        return PlainTextResponse("success")  # 空回复 = 不自动回复

    # 3. 排版出错返回 success（不能让微信看到 500 导致重复推送）
    try:
        reply = handle_message(body)
    except Exception:
        logger.exception("消息处理失败")
        return PlainTextResponse("success")

    return Response(content=reply, media_type="application/xml")
```

### 4. 主动推送

**客服消息（公众号 48h 内）：**

```python
async def send_customer_service_message(openid: str, content: str):
    access_token = await get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"https://api.weixin.qq.com/cgi-bin/message/custom/send"
            f"?access_token={access_token}",
            json={
                "touser": openid,
                "msgtype": "text",
                "text": {"content": content},
            },
        )
    return resp.json()
```

**模板消息：**

```python
async def send_template_message(openid: str, template_id: str, data: dict):
    access_token = await get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"https://api.weixin.qq.com/cgi-bin/message/template/send"
            f"?access_token={access_token}",
            json={
                "touser": openid,
                "template_id": template_id,
                "data": {
                    "first": {"value": "您的订单已发货", "color": "#173177"},
                    "keyword1": {"value": data["order_no"]},
                    "keyword2": {"value": data["express_company"]},
                    "keyword3": {"value": data["express_no"]},
                    "remark": {"value": "点击查看物流详情"},
                },
            },
        )
    return resp.json()
```

### 5. Access Token 管理

```python
import asyncio
from datetime import datetime, timedelta

class AccessTokenManager:
    """微信 access_token 管理器，自动续期。单例模式。"""

    def __init__(self, appid: str, appsecret: str):
        self.appid = appid
        self.appsecret = appsecret
        self._token: str | None = None
        self._expires_at: datetime | None = None
        self._lock = asyncio.Lock()

    async def get_token(self) -> str:
        """获取有效 token。过期自动刷新，并发安全。"""
        if self._token and self._expires_at and datetime.now() < self._expires_at - timedelta(minutes=5):
            return self._token

        async with self._lock:
            # 双重检查：可能其他协程已刷新
            if self._token and self._expires_at and datetime.now() < self._expires_at - timedelta(minutes=5):
                return self._token

            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    "https://api.weixin.qq.com/cgi-bin/token",
                    params={
                        "grant_type": "client_credentials",
                        "appid": self.appid,
                        "secret": self.appsecret,
                    },
                )
                data = resp.json()
                if "errcode" in data and data["errcode"] != 0:
                    raise Exception(f"获取 access_token 失败: {data}")

                self._token = data["access_token"]
                self._expires_at = datetime.now() + timedelta(seconds=data["expires_in"])
                return self._token

# 全局单例
token_manager = AccessTokenManager(appid="wx...", appsecret="...")
```

### 6. 企业微信群机器人

```python
# 企业微信群机器人 —— 最简单的接入方式
async def send_webhook_message(webhook_url: str, content: str):
    """向企业微信群机器人 Webhook 发送消息"""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            webhook_url,
            json={
                "msgtype": "markdown",
                "markdown": {
                    "content": f"""## 告警通知
> 时间：<font color="comment">{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</font>
> 级别：<font color="warning">严重</font>

{content}

[查看详情](https://monitor.example.com)
"""
                },
            },
        )
    result = resp.json()
    if result.get("errcode") != 0:
        raise Exception(f"发送失败: {result}")
    return result

# 使用
# webhook_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"
```

### 7. 常见踩坑记录

| 坑 | 现象 | 解决方案 |
|----|------|----------|
| 5 秒超时 | 用户收到重复消息 | 消息处理 ≤ 2s；复杂逻辑用 `asyncio.create_task` 异步处理 |
| 排重失败 | 同一个操作执行多次 | 基于 MsgId 排重，生产用 Redis SETNX |
| Token 过期 | 所有接口返回 40001 | 使用上述 AccessTokenManager，提前 5 分钟刷新 |
| IP 白名单 | 接口返回 "not in whitelist" | 公众号后台 → 开发 → 基本配置 → IP 白名单 |
| 敏感词拦截 | 消息发送失败 errcode 40001/不详 | 避免政治、色情关键词；重要内容用图片绕过 |
| 模板消息限频 | 用户投诉或取消关注 | 提供退订入口（回复 TD），控制推送频率 |
| XML 特殊字符 | XML 解析失败 | `<![CDATA[...]]>` 包裹所有文本内容 |
| Emoji 受限 | 部分 emoji 显示为方块 | 仅使用微信支持的 emoji 集；公众号图文消息优先 |
| To/From 搞反 | 用户收不到回复或者自己收到 | 回复时 `ToUserName` 填用户 OpenID，`FromUserName` 填公众号 |
| 客服消息 48h 限制 | 无法主动联系用户 | 改用模板消息（长期可用）或引导用户再次互动 |
| 并发限流 | 企业微信 Webhook 每分钟 20 条 | 队列化发送 + 限速器；批量通知合并为一条 |

## Examples

### 示例：智能客服机器人完整流程

```python
import openai
from app.services.intent import detect_intent
from app.services.knowledge_base import search_faq

# 消息处理主流程
async def handle_text(content: str, from_user: str) -> str:
    """处理文本消息，返回回复内容"""

    # 1. 意图识别
    intent = await detect_intent(content)
    #   → "greeting" / "faq" / "complaint" / "transfer_human" / "unknown"

    # 2. 按意图分发
    if intent == "greeting":
        return f"你好！我是智能客服小助手。以下是我能帮你解决的问题：\n\n1. 订单查询\n2. 退款申请\n3. 物流跟踪\n4. 常见问题\n\n直接输入关键词或问题即可。"
    elif intent == "faq":
        answers = await search_faq(content, top=3)
        if answers:
            return "\n\n".join(f"【Q】{a['question']}\n【A】{a['answer']}" for a in answers)
        return "抱歉，没有找到相关问题。请输入「人工」转接人工客服。"
    elif intent == "transfer_human":
        await notify_customer_service(from_user, content)
        return "已通知人工客服，工作时间 9:00-18:00 内会尽快回复。"
    elif intent == "complaint":
        return "非常抱歉给您带来不便。请描述您遇到的问题，我会尽快反馈给相关负责人。"
    else:
        # LLM 兜底回答
        return await llm_reply(content)

# 异步推送处理结果
async def process_order_lookup(from_user: str, keyword: str):
    """耗时操作：查询并推送订单信息（超过 2 秒）"""
    orders = await db.fetch_orders_by_user(from_user)
    # 使用客服消息推送结果
    await send_customer_service_message(
        from_user,
        f"您的最近 3 笔订单：\n" +
        "\n".join(f"{o['order_no']} — ￥{o['amount']} [{o['status']}]" for o in orders[:3])
    )
```
