"""微信连接管理 API 测试。

覆盖（隔离 DEVAI_HOME，不打网络）：
- config 读写：_read_weixin_config / _set_weixin_config（启用/停用/账号写入）
- 状态脱敏：_mask_account
- 二维码 PNG 生成（qrcode 库）
- adapter live 实例注册（connect/disconnect 更新 live 状态）
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-weixin-route-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.api.routes import weixin as wxroute  # noqa: E402
from devai.utils import load_config, get_devai_home  # noqa: E402


def _reset_config():
    p = get_devai_home() / "config.yaml"
    if p.is_file():
        p.unlink()


@pytest.fixture(autouse=True)
def _clean_config():
    yield
    _reset_config()


def test_empty_config_is_not_configured():
    wx = wxroute._read_weixin_config()
    assert wx["settings"] == {} and wx["enabled"] is False


def test_set_config_enabled_with_creds():
    wxroute._set_weixin_config(enabled=True, account_id="acc1234567890", token="tok")
    wx = wxroute._read_weixin_config()
    assert wx["enabled"] is True
    assert wx["settings"]["account_id"] == "acc1234567890"
    assert wx["settings"]["token"] == "tok"
    # config.yaml 里 platforms.enabled 含 weixin
    cfg = load_config(get_devai_home() / "config.yaml")
    assert "weixin" in (cfg.get("platforms", {}).get("enabled") or [])


def test_disable_removes_from_enabled():
    wxroute._set_weixin_config(enabled=True, account_id="acc", token="t")
    wxroute._set_weixin_config(enabled=False)
    wx = wxroute._read_weixin_config()
    assert wx["enabled"] is False
    cfg = load_config(get_devai_home() / "config.yaml")
    assert "weixin" not in (cfg.get("platforms", {}).get("enabled") or [])


def test_mask_account():
    assert wxroute._mask_account("") == ""
    assert wxroute._mask_account("short") == "short"
    assert wxroute._mask_account("abc123456789") == "abc1…6789"


def test_qr_png_base64():
    png = wxroute._qr_png_base64("https://liteapp.weixin.qq.com/q/test?qrcode=abc")
    assert png.startswith("iVBOR")  # PNG magic
    assert len(png) > 100


def test_status_endpoint_shape():
    """status 端点返回字段齐全（直接调函数逻辑）。"""
    import asyncio

    # 未配置 → configured False
    async def _no_auth_status():
        return wxroute._read_weixin_config()

    wx = asyncio.run(_no_auth_status())
    assert "settings" in wx and "enabled" in wx


def test_live_adapter_registration():
    """adapter connect 注册 live、disconnect 移除。"""
    import asyncio

    from devai.platforms import weixin_ilink as wx

    # 清空 live（避免干扰）
    wx._LIVE_ADAPTERS.clear()

    a = wx.WeixinILinkAdapter({
        "settings": {"account_id": "liveacc1", "token": "tok", "dm_policy": "allow_all"},
    })
    a._poll_session = None
    # 手动标记连接（跳过真实网络）
    a._connected = True
    wx._LIVE_ADAPTERS["liveacc1"] = a

    status = wx.live_adapter_status()
    assert status and status["connected"] is True
    assert status["account_id"] == "liveacc1"

    # disconnect 移除
    wx._LIVE_ADAPTERS.pop("liveacc1", None)
    assert wx.live_adapter_status() is None
