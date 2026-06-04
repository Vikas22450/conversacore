import ast
import operator
import os
import time
import wave
import zoneinfo
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Callable

import httpx
import structlog
from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import OutputAudioRawFrame
from pipecat.services.llm_service import FunctionCallParams

log = structlog.get_logger()


def _log_tool_call(fn: Callable) -> Callable:
    """Wraps a tool handler to log invocation, arguments, result, and duration."""
    @wraps(fn)
    async def wrapper(params: FunctionCallParams) -> None:
        tool_name = fn.__name__.replace("_handler", "")
        args = params.arguments or {}
        log.info("tool_call_start", tool=tool_name, arguments=args)
        t0 = time.perf_counter()
        try:
            # Intercept result_callback to log what the tool returned
            original_callback = params.result_callback

            async def logging_callback(result: dict) -> None:
                elapsed = round(time.perf_counter() - t0, 3)
                if "error" in result:
                    log.warning("tool_call_error", tool=tool_name, error=result["error"], duration_s=elapsed)
                else:
                    log.info("tool_call_result", tool=tool_name, result=result, duration_s=elapsed)
                await original_callback(result)

            params.result_callback = logging_callback
            await fn(params)
        except Exception as exc:
            elapsed = round(time.perf_counter() - t0, 3)
            log.error("tool_call_exception", tool=tool_name, error=str(exc), duration_s=elapsed)
            raise

    return wrapper

ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "assets"
_CACHE: dict[str, tuple[bytes, int, int]] = {}

# Aliases: LLM may request e.g. "compassion" - map to existing assets
_ASSET_ALIASES: dict[str, str] = {
    "compassion": "ding",
}


def _load_asset(asset_id: str) -> tuple[bytes, int, int] | None:
    resolved = _ASSET_ALIASES.get(asset_id, asset_id)
    if resolved in _CACHE:
        return _CACHE[resolved]
    path = ASSETS_DIR / f"{resolved}.wav"
    if not path.exists():
        return None
    with wave.open(str(path), "rb") as wf:
        nch = wf.getnchannels()
        sr = wf.getframerate()
        data = wf.readframes(wf.getnframes())
    result = (data, sr, nch)
    _CACHE[resolved] = result
    return result


@_log_tool_call
async def play_audio_handler(params: FunctionCallParams) -> None:
    asset_id = params.arguments.get("asset_id", "ding")
    loaded = _load_asset(asset_id)
    if not loaded:
        await params.result_callback({"error": f"asset not found: {asset_id}"})
        return
    audio_bytes, sample_rate, num_channels = loaded
    frame = OutputAudioRawFrame(
        audio=audio_bytes,
        sample_rate=sample_rate,
        num_channels=num_channels,
    )
    await params.llm.push_frame(frame)
    await params.result_callback({"played": asset_id})


PLAY_AUDIO_SCHEMA = FunctionSchema(
    name="play_audio",
    description="Play a short audio cue to the user. Use for notifications, alerts, or emphasis. Valid assets: ding, compassion.",
    properties={
        "asset_id": {
            "type": "string",
            "description": "Identifier of the audio asset: ding (default), compassion",
            "default": "ding",
        },
    },
    required=[],
)

# ---------------------------------------------------------------------------
# get_current_time
# ---------------------------------------------------------------------------

@_log_tool_call
async def get_current_time_handler(params: FunctionCallParams) -> None:
    tz_name = params.arguments.get("timezone", "UTC")
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, KeyError):
        await params.result_callback({"error": f"Unknown timezone: {tz_name}"})
        return
    now = datetime.now(tz)
    await params.result_callback({
        "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": tz_name,
        "day_of_week": now.strftime("%A"),
    })


GET_CURRENT_TIME_SCHEMA = FunctionSchema(
    name="get_current_time",
    description="Get the current date and time. Use whenever the user asks what time or date it is.",
    properties={
        "timezone": {
            "type": "string",
            "description": "IANA timezone name, e.g. 'Asia/Kolkata', 'America/New_York', 'UTC'. Defaults to UTC.",
            "default": "UTC",
        },
    },
    required=[],
)

# ---------------------------------------------------------------------------
# get_weather
# Uses Open-Meteo (free, no API key required) + geocoding API.
# ---------------------------------------------------------------------------

@_log_tool_call
async def get_weather_handler(params: FunctionCallParams) -> None:
    city = params.arguments.get("city", "").strip()
    if not city:
        await params.result_callback({"error": "city is required"})
        return

    async with httpx.AsyncClient(timeout=8.0) as client:
        geo_resp = await client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "en", "format": "json"},
        )
        geo_data = geo_resp.json()
        results = geo_data.get("results")
        if not results:
            await params.result_callback({"error": f"Could not find location: {city}"})
            return

        loc = results[0]
        wx_resp = await client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "current_weather": True,
                "hourly": "relative_humidity_2m",
                "forecast_days": 1,
            },
        )
        wx = wx_resp.json()

    current = wx.get("current_weather", {})
    humidity = wx.get("hourly", {}).get("relative_humidity_2m", [None])[0]

    wmo_codes = {
        0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
        45: "fog", 48: "icy fog", 51: "light drizzle", 53: "moderate drizzle",
        55: "heavy drizzle", 61: "light rain", 63: "moderate rain", 65: "heavy rain",
        71: "light snow", 73: "moderate snow", 75: "heavy snow", 80: "rain showers",
        85: "snow showers", 95: "thunderstorm", 99: "thunderstorm with hail",
    }
    condition = wmo_codes.get(current.get("weathercode", -1), "unknown")

    await params.result_callback({
        "city": loc.get("name", city),
        "country": loc.get("country", ""),
        "temperature_c": current.get("temperature"),
        "temperature_f": round(current.get("temperature", 0) * 9 / 5 + 32, 1),
        "wind_speed_kmh": current.get("windspeed"),
        "condition": condition,
        "humidity_pct": humidity,
    })


GET_WEATHER_SCHEMA = FunctionSchema(
    name="get_weather",
    description="Get current weather for any city. Use when the user asks about weather or temperature.",
    properties={
        "city": {
            "type": "string",
            "description": "City name, e.g. 'Mumbai', 'London', 'New York'",
        },
    },
    required=["city"],
)

# ---------------------------------------------------------------------------
# calculator
# Safe arithmetic evaluator — no eval(), uses AST only.
# ---------------------------------------------------------------------------

_SAFE_OPS: dict = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _safe_eval(node: ast.AST) -> float:
    if isinstance(node, ast.BinOp):
        op = type(node.op)
        if op not in _SAFE_OPS:
            raise ValueError(f"Unsupported operator: {op}")
        return _SAFE_OPS[op](_safe_eval(node.left), _safe_eval(node.right))
    elif isinstance(node, ast.UnaryOp):
        op = type(node.op)
        if op not in _SAFE_OPS:
            raise ValueError(f"Unsupported operator: {op}")
        return _SAFE_OPS[op](_safe_eval(node.operand))
    elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    raise ValueError(f"Unsupported expression node: {type(node)}")


@_log_tool_call
async def calculator_handler(params: FunctionCallParams) -> None:
    expression = params.arguments.get("expression", "").strip()
    if not expression:
        await params.result_callback({"error": "expression is required"})
        return
    try:
        tree = ast.parse(expression, mode="eval")
        result = _safe_eval(tree.body)
        display = int(result) if result == int(result) else round(result, 10)
        await params.result_callback({"expression": expression, "result": display})
    except ZeroDivisionError:
        await params.result_callback({"error": "Division by zero"})
    except Exception as exc:
        await params.result_callback({"error": f"Could not evaluate: {exc}"})


CALCULATOR_SCHEMA = FunctionSchema(
    name="calculator",
    description=(
        "Evaluate a mathematical expression and return the result. "
        "Use for any arithmetic the user asks about: addition, subtraction, multiplication, "
        "division, powers, percentages. Always use this tool instead of computing mentally."
    ),
    properties={
        "expression": {
            "type": "string",
            "description": "A mathematical expression using +, -, *, /, **, %, //. E.g. '(12 + 8) * 3.5'",
        },
    },
    required=["expression"],
)

# ---------------------------------------------------------------------------
# web_search
# Primary: Tavily API (if TAVILY_API_KEY is set) — designed for LLM agents,
#          free tier 1000 req/month at https://tavily.com
# Fallback: DuckDuckGo Instant Answer API (no key, returns abstracts for
#           factual queries only — limited but always works)
# ---------------------------------------------------------------------------

async def _search_tavily(query: str, max_results: int, api_key: str) -> dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": max_results,
                "include_answer": True,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    snippets = []
    for r in data.get("results", []):
        title = r.get("title", "")
        content = (r.get("content", "") or "")[:200]
        if title and content:
            snippets.append(f"{title}: {content}")

    return {
        "source": "Tavily",
        "answer": data.get("answer", ""),
        "results": snippets,
    }


async def _search_duckduckgo(query: str) -> dict:
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.get(
            "https://api.duckduckgo.com/",
            params={
                "q": query,
                "format": "json",
                "no_html": 1,
                "skip_disambig": 1,
            },
            headers={"User-Agent": "VoiceAgent/1.0"},
        )
        resp.raise_for_status()
        data = resp.json()

    abstract = data.get("AbstractText", "").strip()
    answer = data.get("Answer", "").strip()
    related = []
    for topic in (data.get("RelatedTopics", []) or [])[:3]:
        if isinstance(topic, dict) and topic.get("Text"):
            related.append(topic["Text"][:200])

    if not (abstract or answer or related):
        return {
            "source": "DuckDuckGo",
            "answer": "",
            "results": [],
            "note": "DuckDuckGo Instant Answer returned no abstract for this query. For broader web results, set TAVILY_API_KEY in .env (free at tavily.com).",
        }

    return {
        "source": "DuckDuckGo",
        "answer": answer or abstract,
        "results": related,
    }


@_log_tool_call
async def web_search_handler(params: FunctionCallParams) -> None:
    query = params.arguments.get("query", "").strip()
    if not query:
        await params.result_callback({"error": "query is required"})
        return

    max_results = min(int(params.arguments.get("max_results", 3)), 5)
    tavily_key = os.getenv("TAVILY_API_KEY", "")

    try:
        if tavily_key:
            result = await _search_tavily(query, max_results, tavily_key)
        else:
            result = await _search_duckduckgo(query)
        await params.result_callback(result)
    except Exception as exc:
        await params.result_callback({"error": f"Search failed: {exc}"})


WEB_SEARCH_SCHEMA = FunctionSchema(
    name="web_search",
    description=(
        "Search the web for current information, recent events, or any topic the user asks "
        "about. Use this whenever the user asks about something that may be outside your "
        "training data, including recent news, current stock prices, latest product releases, "
        "people in the news, or any factual question you are not 100% certain about."
    ),
    properties={
        "query": {
            "type": "string",
            "description": "The search query — concise, like what you would type into a search engine.",
        },
        "max_results": {
            "type": "integer",
            "description": "Number of results to return (1-5, default 3). Only used when Tavily is configured.",
            "default": 3,
        },
    },
    required=["query"],
)


# ---------------------------------------------------------------------------
# Schema registry
# ---------------------------------------------------------------------------

def get_tools_schema() -> ToolsSchema:
    return ToolsSchema(standard_tools=[
        PLAY_AUDIO_SCHEMA,
        GET_CURRENT_TIME_SCHEMA,
        GET_WEATHER_SCHEMA,
        CALCULATOR_SCHEMA,
        WEB_SEARCH_SCHEMA,
    ])
