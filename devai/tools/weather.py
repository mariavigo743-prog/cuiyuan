"""天气查询工具 — 实时获取城市天气信息。

使用中国气象局公开 API 或免费天气服务。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

import httpx

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# wttr.in 返回英文天气描述 → 中文映射（lang=zh 时用）
_WEATHER_ZH = {
    "sunny": "晴", "clear": "晴", "partly cloudy": "多云",
    "cloudy": "阴", "overcast": "阴", "mist": "薄雾",
    "fog": "雾", "freezing fog": "冻雾", "light rain": "小雨",
    "light drizzle": "毛毛雨", "drizzle": "毛毛雨", "patchy rain possible": "局部有雨",
    "rain": "雨", "heavy rain": "大雨", "moderate rain": "中雨",
    "light rain shower": "小阵雨", "light showers": "小阵雨",
    "moderate or heavy rain shower": "中到大阵雨", "thundery outbreaks possible": "可能有雷暴",
    "thunderstorm": "雷阵雨", "moderate or heavy rain with thunder": "雷雨",
    "snow": "雪", "light snow": "小雪", "heavy snow": "大雪",
    "light sleet": "小冰粒", "freezing rain": "冻雨",
    "light freezing rain": "小冻雨", "blowing snow": "风雪",
    "light snow showers": "小阵雪", "patchy snow possible": "局部有雪",
    "hail": "冰雹", "sleet": "雨夹雪", "windy": "大风",
    "dust": "沙尘", "haze": "霾", "smoke": "烟霾",
}


def _weather_zh(desc: str) -> str:
    """英文天气描述 → 中文。未知保留原文。"""
    if not desc:
        return "未知"
    key = desc.strip().lower()
    return _WEATHER_ZH.get(key, desc)


def register_weather_tool() -> None:
    """注册 weather 工具。"""
    registry.register(
        "weather",
        "web",
        {
            "name": "weather",
            "description": (
                "实时天气查询工具。获取指定城市的当前天气、温度、湿度、风向等信息。\n\n"
                "**适用场景：**\n"
                "- 查询当前天气状况\n"
                "- 获取今日天气预报\n"
                "- 了解温度、湿度、风力等详细信息\n\n"
                "**注意：**\n"
                "- 使用中国气象局公开数据源\n"
                "- 支持国内主要城市\n"
                "- 数据可能有 1-3 小时延迟\n\n"
                "参数：\n"
                "- `city`: 城市名称（必填），如 '北京'、'上海'、'天津'\n"
                "- `lang`: 返回语言，可选 `'zh'`(中文) / `'en'`(英文)，默认中文"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "城市名称，如 '北京'、'上海'、'天津'",
                    },
                    "lang": {
                        "type": "string",
                        "description": "返回语言：'zh'=中文，'en'=英文",
                        "enum": ["zh", "en"],
                        "default": "zh",
                    },
                },
                "required": ["city"],
            },
        },
        handle_weather_query,
        description="查询指定城市的实时天气",
    )


def handle_weather_query(args: dict, agent: Any = None) -> str:
    """查询天气。

    Args:
        args: 工具参数字典。
            - city (str): 城市名称。
            - lang (str, optional): 返回语言。
        agent: Agent 实例（未使用）。

    Returns:
        天气信息字符串。
    """
    import json
    from urllib.parse import quote

    city = args.get("city", "")
    if not city or not city.strip():
        return tool_error("city 为必填项")

    lang = args.get("lang", "zh")

    try:
        # 使用 wttr.in 免费天气 API（无需 API Key）
        # 中文城市名必须 URL 编码（wttr.in/天津? 会失败/返回错误）。
        # 多词城市（如 "New York"）用 + 连接；中文单词 quote 即可。
        city_enc = quote(city.strip())
        weather_url = f"https://wttr.in/{city_enc}?format=j1&lang={lang}"

        with httpx.Client(timeout=15.0) as client:
            resp = client.get(weather_url)
            resp.raise_for_status()
            data = resp.json()

        # 解析 JSON 响应
        result = _parse_wttr_response(data, lang)

        if result:
            return result
        else:
            return tool_error(f"无法获取 {city} 的天气信息")

    except httpx.TimeoutException:
        logger.warning("天气查询超时 (city=%r)", city)
        return tool_error("天气查询超时，请稍后重试")
    except httpx.RequestError as e:
        logger.error("天气查询失败：%s", e)
        return tool_error(f"网络错误：{str(e)}")
    except Exception as e:
        logger.exception("天气查询异常 (city=%r)", city)
        return tool_error(f"查询失败：{str(e)}")


def _parse_wttr_response(data: dict, lang: str) -> str:
    """解析 wttr.in 的 JSON 响应。

    wttr.in 返回格式：
    {
      "current_condition": [{
        "temp_C": "25",
        "weatherDesc": [{"value": "Sunny"}],
        "humidity": "60",
        "windspeedKmph": "15",
        "winddir16Point": "NE",
        ...
      }],
      "weather": [{
        "date": "2024-01-01",
        "maxtempC": "28",
        "mintempC": "18",
        ...
      }]
    }
    """
    current = data.get("current_condition", [])
    if not current:
        return None

    c = current[0]

    # 提取当前天气
    temp_c = c.get("temp_C", "?")
    weather_raw = c.get("weatherDesc", [{}])[0].get("value", "未知")
    weather = _weather_zh(weather_raw) if lang == "zh" else weather_raw
    humidity = c.get("humidity", "?")
    wind = c.get("windspeedKmph", "?")
    wind_dir = c.get("winddir16Point", "?")
    feels_like = c.get("FeelsLikeC", temp_c)

    # 提取今日预报
    forecast = data.get("weather", [])
    today_max = forecast[0].get("maxtempC", "?") if forecast else "?"
    today_min = forecast[0].get("mintempC", "?") if forecast else "?"

    if lang == "zh":
        return (
            f"🌤️ **当前天气**\n"
            f"温度：{temp_c}°C（体感 {feels_like}°C）\n"
            f"天气：{weather}\n"
            f"湿度：{humidity}%\n"
            f"风力：{wind} km/h {wind_dir}\n\n"
            f"📅 **今日预报**\n"
            f"最高：{today_max}°C | 最低：{today_min}°C\n\n"
            f"💡 温馨提示：数据可能有 1-3 小时延迟，请以当地气象台预报为准。"
        )
    else:
        return (
            f"🌤️ **Current Weather**\n"
            f"Temperature: {temp_c}°C (Feels like {feels_like}°C)\n"
            f"Condition: {weather}\n"
            f"Humidity: {humidity}%\n"
            f"Wind: {wind} km/h {wind_dir}\n\n"
            f"📅 **Today's Forecast**\n"
            f"High: {today_max}°C | Low: {today_min}°C"
        )


# ── 自动注册 ──────────────────────────────────────────────

register_weather_tool()
logger.debug("weather 工具已注册")
