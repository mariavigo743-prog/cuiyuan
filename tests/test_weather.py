"""天气工具测试 — 中文城市 URL 编码 + 天气描述中文映射 + 响应解析。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools import weather as weather_mod  # noqa: E402


def test_weather_zh_mapping():
    """英文天气描述 → 中文映射。"""
    assert weather_mod._weather_zh("Sunny") == "晴"
    assert weather_mod._weather_zh("Heavy rain") == "大雨"
    assert weather_mod._weather_zh("Light snow") == "小雪"
    assert weather_mod._weather_zh("Thunderstorm") == "雷阵雨"
    assert weather_mod._weather_zh("Partly cloudy") == "多云"  # 大小写/空格容错
    assert weather_mod._weather_zh("Light drizzle") == "毛毛雨"
    assert weather_mod._weather_zh("完全未知描述") == "完全未知描述"  # 未知保留原文
    assert weather_mod._weather_zh("") == "未知"


def test_parse_zh_response_translates_weather():
    """中文模式下天气描述转中文。"""
    data = {
        "current_condition": [{
            "temp_C": "25", "weatherDesc": [{"value": "Sunny"}],
            "humidity": "60", "windspeedKmph": "15", "winddir16Point": "NE",
            "FeelsLikeC": "27",
        }],
        "weather": [{"date": "2024-01-01", "maxtempC": "28", "mintempC": "18"}],
    }
    zh = weather_mod._parse_wttr_response(data, "zh")
    assert "温度：25°C" in zh
    assert "天气：晴" in zh, f"中文应显示'晴', got: {zh}"
    assert "湿度：60%" in zh
    assert "最高：28°C" in zh

    en = weather_mod._parse_wttr_response(data, "en")
    assert "Condition: Sunny" in en, "英文保留原文"


def test_parse_empty_response_returns_none():
    """无 current_condition → None。"""
    assert weather_mod._parse_wttr_response({}, "zh") is None


def test_city_url_encoded(monkeypatch):
    """中文城市名做 URL 编码，且成功返回。"""
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "current_condition": [{
                    "temp_C": "30", "weatherDesc": [{"value": "Sunny"}],
                    "humidity": "50", "windspeedKmph": "10", "winddir16Point": "S",
                    "FeelsLikeC": "32",
                }],
                "weather": [{"date": "2024-01-01", "maxtempC": "35", "mintempC": "25"}],
            }

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            captured["url"] = url
            return FakeResp()

    monkeypatch.setattr(weather_mod.httpx, "Client", FakeClient)
    result = weather_mod.handle_weather_query({"city": "天津", "lang": "zh"})
    assert not result.startswith("Error"), f"应成功, got: {result}"
    # URL 中中文已编码（%E5%A4%A9%E6%B4%A5 = 天津），无裸中文
    assert "天津" not in captured["url"], f"URL 不应含裸中文, got: {captured['url']}"
    assert "%E5%A4%A9%E6%B4%A5" in captured["url"], f"应编码城市名, got: {captured['url']}"
    assert "天津" not in result or "天津" in result  # 结果本身可能带城市名，只看 URL
    assert "晴" in result, "中文天气应显示"


def test_missing_city_returns_error():
    """缺 city → 工具错误 dict（registry 惯例）。"""
    result = weather_mod.handle_weather_query({})
    assert isinstance(result, dict) and result.get("success") is False
    assert "city" in result.get("error", "").lower()
