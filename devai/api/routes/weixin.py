"""微信（iLink）连接管理 API — 前端可操作的绑定/状态/启停。

让用户在设置面板里直接：
- 查看微信连接状态（已绑定 / 已启用 / 已连接）
- 点「扫码绑定」→ 显示二维码 → 手机微信扫码 → 自动保存配置
- 启用 / 停用微信网关

所有配置读写走 ``config.yaml``（``platforms.weixin`` 段 + ``platforms.enabled``），
由 ``utils.load_config`` / ``save_config`` 完成。连接状态来自 adapter 的
模块级 live 注册（``weixin_ilink.live_adapter_status``）。
"""
from __future__ import annotations

import base64
import io
import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.utils import cfg_get, get_devai_home, load_config, save_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/weixin", tags=["weixin"])


def _config_path():
    return get_devai_home() / "config.yaml"


def _read_weixin_config() -> dict:
    """读取 config.yaml 里 platforms.weixin 段。"""
    cfg = load_config(_config_path())
    platforms = cfg.get("platforms") or {}
    if isinstance(platforms, list):
        for entry in platforms:
            if isinstance(entry, dict) and entry.get("platform") == "weixin":
                return {
                    "settings": entry.get("settings") or {},
                    "enabled": bool(entry.get("enabled", False)),
                }
        return {"settings": {}, "enabled": False}
    return {
        "settings": platforms.get("weixin") or {},
        "enabled": "weixin" in (platforms.get("enabled") or []),
    }


def _set_weixin_config(enabled: bool, **settings: Any) -> None:
    """写 config.yaml platforms.weixin 段（合并 settings）。"""
    cfg = load_config(_config_path()) or {}
    platforms = cfg.setdefault("platforms", {})
    if isinstance(platforms, list):
        entry = next(
            (e for e in platforms if isinstance(e, dict) and e.get("platform") == "weixin"),
            None,
        )
        if entry is None:
            entry = {"platform": "weixin"}
            platforms.append(entry)
        entry["enabled"] = enabled
        cur = entry.setdefault("settings", {})
        for k, v in settings.items():
            if v is not None:
                cur[k] = v
        # enabled 列表同步
        enabled_list = [p for p in cfg.get("platforms", {}).get("enabled", []) if p != "weixin"]
        # 注意：列表格式时 enabled 由 entry 决定
    else:
        if enabled:
            platforms["enabled"] = [p for p in platforms.get("enabled", []) if p != "weixin"] + ["weixin"]
        else:
            platforms["enabled"] = [p for p in platforms.get("enabled", []) if p != "weixin"]
        wx = platforms.setdefault("weixin", {})
        for k, v in settings.items():
            if v is not None:
                wx[k] = v
    save_config(cfg, _config_path())


def _mask_account(account_id: str) -> str:
    """脱敏显示 account_id。"""
    if not account_id:
        return ""
    return account_id if len(account_id) <= 8 else f"{account_id[:4]}…{account_id[-4:]}"


# ── 请求模型 ──────────────────────────────────────────────────────────────


class WeixinToggleRequest(BaseModel):
    enabled: bool = Field(..., description="启用 / 停用微信网关")


# ── 二维码 PNG 生成（qrcode 库） ──────────────────────────────────────────


def _qr_png_base64(data: str, box_size: int = 8) -> str:
    """生成二维码 PNG 的 base64（供前端 <img> 直接显示）。"""
    import qrcode

    qr = qrcode.QRCode(box_size=box_size, border=2)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# 当前扫码会话（单会话：最新一次 POST /qrcode 的 qrcode_value）
_QR_SESSION: dict[str, Any] = {}


# ── 端点 ──────────────────────────────────────────────────────────────────


@router.get("/status", summary="微信连接状态")
async def weixin_status(user: dict = Depends(get_current_user)):
    """返回微信网关的配置 + 连接状态。"""
    wx = _read_weixin_config()
    settings = wx.get("settings") or {}
    account_id = str(settings.get("account_id") or "")
    has_token = bool(settings.get("token") or "")

    live = None
    try:
        from devai.platforms.weixin_ilink import live_adapter_status

        live = live_adapter_status()
    except Exception:
        pass

    # 进程内是否实际连接（可能来自 CLI gateway start 或 run_single 随启）
    connected = bool(live and live.get("connected"))
    live_account = (live or {}).get("account_id") or ""

    return {
        "configured": bool(account_id and has_token),
        "enabled": bool(wx.get("enabled")),
        "connected": connected,
        "account_id": _mask_account(account_id),
        "live_account_id": _mask_account(live_account) if live_account else "",
        "fatal_error": (live or {}).get("fatal_error"),
        "has_qr_session": bool(_QR_SESSION.get("qrcode_value")),
        "hint": "已在设置面板绑定微信号后，重启服务（或运行 devai gateway start -p weixin）生效",
    }


@router.post("/qrcode", summary="开始微信扫码绑定")
async def weixin_start_qr(user: dict = Depends(get_current_user)):
    """请求腾讯 iLink 生成绑定二维码，返回二维码图片 + 扫码链接。

    Returns:
        {
          "qrcode_value": str,      # 轮询状态用
          "liteapp_url": str,       # 手机可直接打开的扫码链接
          "qr_png_base64": str,     # 二维码 PNG（data:image/png;base64 直接显示）
        }
    """
    try:
        from devai.platforms import weixin_ilink as wx

        import aiohttp

        async def _fetch() -> dict:
            async with aiohttp.ClientSession(trust_env=True) as session:
                return await wx._api_get(
                    session,
                    base_url=wx.ILINK_BASE_URL,
                    endpoint=f"{wx.EP_GET_BOT_QR}?bot_type=3",
                    timeout_ms=wx.QR_TIMEOUT_MS,
                )

        qr_resp = await _fetch()
    except Exception as exc:
        logger.exception("获取微信二维码失败")
        raise HTTPException(status_code=502, detail=f"获取二维码失败: {exc}")

    qrcode_value = str(qr_resp.get("qrcode") or "")
    liteapp_url = str(qr_resp.get("qrcode_img_content") or "")
    if not qrcode_value:
        raise HTTPException(status_code=502, detail="腾讯接口未返回二维码")

    _QR_SESSION.update({
        "qrcode_value": qrcode_value,
        "liteapp_url": liteapp_url,
        "created_at": time.time(),
        "base_url": wx.ILINK_BASE_URL,
    })

    scan_data = liteapp_url or qrcode_value
    try:
        png = _qr_png_base64(scan_data)
    except Exception:
        png = ""

    logger.info("用户 %s 发起微信扫码绑定", user.get("user_id", ""))
    return {
        "qrcode_value": qrcode_value,
        "liteapp_url": liteapp_url,
        "qr_png_base64": png,
        "expires_in": 480,
    }


@router.get("/qrcode-status", summary="轮询扫码状态")
async def weixin_qr_status(
    qrcode: str = "",
    user: dict = Depends(get_current_user),
):
    """轮询二维码扫码状态。

    Returns:
        {
          "status": "wait" | "scaned" | "confirmed" | "expired" | "unknown",
          "account_id": str,       # confirmed 时
          "configured": bool,      # confirmed 后是否已保存配置
          "need_restart": bool,    # 配置已保存但需重启才连接
        }
    """
    qv = qrcode or _QR_SESSION.get("qrcode_value", "")
    if not qv:
        return {"status": "unknown", "message": "无进行中的扫码会话，请重新发起"}

    try:
        from devai.platforms import weixin_ilink as wx

        import aiohttp

        base_url = str(_QR_SESSION.get("base_url") or wx.ILINK_BASE_URL)

        async def _fetch() -> dict:
            async with aiohttp.ClientSession(trust_env=True) as session:
                return await wx._api_get(
                    session,
                    base_url=base_url,
                    endpoint=f"{wx.EP_GET_QR_STATUS}?qrcode={qv}",
                    timeout_ms=wx.QR_TIMEOUT_MS,
                )

        status_resp = await _fetch()
    except Exception as exc:
        logger.warning("轮询微信扫码状态失败: %s", exc)
        return {"status": "wait", "message": "轮询失败，将重试"}

    status = str(status_resp.get("status") or "wait")
    if status == "confirmed":
        account_id = str(status_resp.get("ilink_bot_id") or "")
        token = str(status_resp.get("bot_token") or "")
        base_url = str(status_resp.get("baseurl") or wx.ILINK_BASE_URL)
        if account_id and token:
            # 保存到 config.yaml（启用）
            _set_weixin_config(enabled=True, account_id=account_id, token=token, base_url=base_url)
            # 也保存到凭据文件（adapter 启动时无 token 可恢复）
            try:
                from devai.platforms.weixin_ilink import save_weixin_account

                save_weixin_account(account_id, token, base_url, str(status_resp.get("ilink_user_id") or ""))
            except Exception:
                pass
            _QR_SESSION.clear()
            logger.info("微信扫码绑定成功 (tenant=%s, account=%s)", user.get("tenant_id", ""), account_id)
            return {
                "status": "confirmed",
                "account_id": account_id,
                "configured": True,
                "need_restart": True,
            }
        return {"status": "confirmed", "message": "扫码成功但凭据不完整", "configured": False}
    if status == "expired":
        return {"status": "expired", "message": "二维码已过期，请重新发起绑定"}
    if status in ("scaned", "scaned_but_redirect"):
        return {"status": "scaned", "message": "已扫码，请在微信里确认"}
    return {"status": "wait", "message": "等待扫码…"}


@router.post("/set-enabled", summary="启用/停用微信网关")
async def weixin_set_enabled(
    body: WeixinToggleRequest,
    user: dict = Depends(get_current_user),
):
    """启用 / 停用微信网关（改 config.yaml platforms.enabled）。"""
    _set_weixin_config(enabled=body.enabled)
    logger.info(
        "用户 %s %s 微信网关",
        user.get("user_id", ""),
        "启用" if body.enabled else "停用",
    )
    return {
        "success": True,
        "enabled": body.enabled,
        "hint": "重启服务后生效" if body.enabled else "已停用",
    }
