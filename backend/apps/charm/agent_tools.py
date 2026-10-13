"""Bounded information tools for Charm's DeepSeek voice agent.

The LLM chooses when to call these functions. LiveKit only transports the
conversation and executes the functions that this server explicitly exposes.
"""

import ast
import html
import json
import math
import operator
import os
import re
from datetime import datetime
from ipaddress import ip_address
from urllib.parse import quote
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

WIKIPEDIA_SEARCH = "https://api.wikimedia.org/core/v1/wikipedia/{language}/search/page"
TAVILY_SEARCH = "https://api.tavily.com/search"
TAVILY_EXTRACT = "https://api.tavily.com/extract"
BRAVE_SEARCH = "https://api.search.brave.com/res/v1/web/search"
USER_AGENT = "CharmTechnologyAssistant/0.1 (https://charmtechnology.net)"
MAX_QUERY = 300


def current_time(timezone: str = "Asia/Dubai") -> str:
    """Return the actual current date and time in an IANA time zone."""
    try:
        zone = ZoneInfo(timezone.strip())
    except (ZoneInfoNotFoundError, ValueError, AttributeError):
        return "Unknown time zone. Use an IANA name such as Asia/Dubai or Europe/London."
    now = datetime.now(zone)
    return f"{now.isoformat(timespec='seconds')} ({timezone})"


_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def calculate(expression: str) -> str:
    """Evaluate basic arithmetic without executing code or exposing the host."""
    if not isinstance(expression, str) or len(expression) > 120:
        return "Calculation is too long."
    try:
        tree = ast.parse(expression, mode="eval")

        def visit(node, depth=0):
            if depth > 12:
                raise ValueError
            if isinstance(node, ast.Expression):
                return visit(node.body, depth + 1)
            if isinstance(node, ast.Constant) and type(node.value) in (int, float):
                value = node.value
            elif isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
                value = _UNARY[type(node.op)](visit(node.operand, depth + 1))
            elif isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
                left, right = visit(node.left, depth + 1), visit(node.right, depth + 1)
                if isinstance(node.op, ast.Pow) and (abs(right) > 12 or abs(left) > 1_000_000):
                    raise ValueError
                value = _OPERATORS[type(node.op)](left, right)
            else:
                raise ValueError
            if not math.isfinite(value) or abs(value) > 1e15:
                raise ValueError
            return value

        result = visit(tree)
        return str(int(result) if isinstance(result, float) and result.is_integer() else result)
    except (SyntaxError, ValueError, TypeError, OverflowError, ZeroDivisionError):
        return "I can calculate only basic arithmetic with reasonable-sized numbers."


def _plain(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return html.unescape(re.sub(r"<[^>]*>", "", value)).strip()[:limit]


async def search_reference(query: str, language: str = "en") -> str:
    """Search Wikipedia for background information, with source URLs."""
    query = query.strip() if isinstance(query, str) else ""
    if not query or len(query) > MAX_QUERY:
        return "Use a search query of 1 to 300 characters."
    language = "ar" if language == "ar" else "en"
    url = WIKIPEDIA_SEARCH.format(language=language)
    timeout = aiohttp.ClientTimeout(total=7)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
            async with client.get(url, params={"q": query, "limit": "3"}, allow_redirects=False) as response:
                if response.status != 200:
                    return "Reference search is unavailable right now."
                raw = await response.content.read(100_001)
                if len(raw) > 100_000:
                    return "Reference search is unavailable right now."
                data = json.loads(raw)
    except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
        return "Reference search is unavailable right now."
    pages = data.get("pages", []) if isinstance(data, dict) else []
    if not isinstance(pages, list):
        return "Reference search is unavailable right now."
    lines = []
    for page in pages[:3]:
        if not isinstance(page, dict):
            continue
        title = _plain(page.get("title"), 120)
        excerpt = _plain(page.get("excerpt"), 450)
        key = page.get("key")
        if title and isinstance(key, str) and len(key) <= 200:
            lines.append(f"{title}: {excerpt} Source: https://{language}.wikipedia.org/wiki/{quote(key, safe='')}")
    return "\n".join(lines) if lines else "No matching reference article found."


async def _search_tavily(query: str, key: str) -> str:
    """Use one Tavily basic-search credit and return short cited snippets."""
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
        }) as client:
            async with client.post(TAVILY_SEARCH, json={
                "query": query, "search_depth": "basic", "topic": "general", "max_results": 5,
                "include_answer": False, "include_raw_content": False,
                "include_published_date": True, "auto_parameters": False,
            }, allow_redirects=False) as response:
                if response.status != 200:
                    return "Live web search is unavailable right now."
                raw = await response.content.read(200_001)
                if len(raw) > 200_000:
                    return "Live web search is unavailable right now."
                data = json.loads(raw)
    except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
        return "Live web search is unavailable right now."
    results = data.get("results", []) if isinstance(data, dict) else []
    if not isinstance(results, list):
        return "Live web search is unavailable right now."
    lines = []
    for item in results[:5]:
        if not isinstance(item, dict):
            continue
        url = item.get("url", "")
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 1000:
            continue
        title = _plain(item.get("title"), 120)
        content = _plain(item.get("content"), 400)
        published = _plain(item.get("published_date"), 60)
        lines.append(f"{title}: {content} Published: {published or 'unknown'}. Source: {url}")
    return "\n".join(lines) if lines else "No matching web results found."


async def _search_brave(query: str, key: str) -> str:
    """Preserve the existing Brave Search integration as an alternative."""
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={
            "Accept": "application/json", "X-Subscription-Token": key,
        }) as client:
            async with client.get(BRAVE_SEARCH, params={"q": query, "count": "5"},
                                  allow_redirects=False) as response:
                if response.status != 200:
                    return "Live web search is unavailable right now."
                raw = await response.content.read(200_001)
                if len(raw) > 200_000:
                    return "Live web search is unavailable right now."
                data = json.loads(raw)
    except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
        return "Live web search is unavailable right now."
    web = data.get("web") if isinstance(data, dict) else None
    results = web.get("results", []) if isinstance(web, dict) else []
    if not isinstance(results, list):
        return "Live web search is unavailable right now."
    lines = []
    for item in results[:5]:
        if not isinstance(item, dict):
            continue
        url = item.get("url", "")
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 1000:
            continue
        title = _plain(item.get("title"), 120)
        description = _plain(item.get("description"), 400)
        lines.append(f"{title}: {description} Source: {url}")
    return "\n".join(lines) if lines else "No matching web results found."


async def search_web(query: str) -> str:
    """Search current web results, using configured Brave if Tavily fails."""
    query = query.strip() if isinstance(query, str) else ""
    if not query or len(query) > MAX_QUERY:
        return "Use a search query of 1 to 300 characters."
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    brave_key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    if tavily_key:
        result = await _search_tavily(query, tavily_key)
        if result != "Live web search is unavailable right now." or not brave_key:
            return result
    if brave_key:
        return await _search_brave(query, brave_key)
    return "Live web search is not configured. Say that current information cannot be verified."


async def read_web_source(url: str) -> str:
    """Read one public search result only when its snippet is insufficient."""
    if not isinstance(url, str) or len(url) > 1000:
        return "Use one public HTTPS source URL."
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return "Use one public HTTPS source URL."
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or port not in (None, 443) or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal", ".invalid", ".test"))
            or "." not in host):
        return "Use one public HTTPS source URL."
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        return "Use one public HTTPS source URL."
    key = os.getenv("TAVILY_API_KEY", "").strip()
    if not key:
        return "Source reading is unavailable; use the search snippets and state their limits."
    timeout = aiohttp.ClientTimeout(total=12)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
        }) as client:
            async with client.post(TAVILY_EXTRACT, json={
                "urls": [url], "extract_depth": "basic", "include_images": False,
            }, allow_redirects=False) as response:
                if response.status != 200:
                    return "Source reading is unavailable right now."
                raw = await response.content.read(300_001)
                if len(raw) > 300_000:
                    return "Source reading is unavailable right now."
                data = json.loads(raw)
    except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
        return "Source reading is unavailable right now."
    results = data.get("results", []) if isinstance(data, dict) else []
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return "This source could not be read."
    item = results[0]
    returned_url = item.get("url", "")
    if not isinstance(returned_url, str) or not returned_url.startswith("https://"):
        return "This source could not be read."
    content = _plain(item.get("raw_content"), 2800)
    return f"Source: {returned_url}\n{content}" if content else "This source had no readable text."
