"""Built-in native web search tool (`web_search`) — zero-config multi-engine with graceful fallback.

Search backend priority:
1. Optional Tavily API (when TAVILY_API_KEY is configured)
2. Optional Brave Search API (when BRAVE_API_KEY is configured)
3. Bing RSS XML search (zero API key, fast structured results, CJK + English friendly)
4. DuckDuckGo HTML fallback
5. Wikipedia OpenSearch fallback
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from app.tools.base import BaseTool

logger = logging.getLogger(__name__)

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_CACHE_TTL_SECONDS = 300  # 5 minutes
_CACHE_MAX_ENTRIES = 64


@dataclass
class SearchItem:
    title: str
    url: str
    snippet: str


def _clean_html_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return " ".join(text.split())


class WebSearchTool(BaseTool):
    """Built-in internet search tool returning structured titles, URLs, and snippets."""

    def __init__(
        self,
        *,
        timeout_seconds: int = 12,
        proxy_url: str = "",
        tavily_api_key: str = "",
        brave_api_key: str = "",
    ) -> None:
        self._timeout = max(3, int(timeout_seconds))
        self._proxy_url = (proxy_url or "").strip()
        self._tavily_key = (tavily_api_key or "").strip()
        self._brave_key = (brave_api_key or "").strip()
        self._cache: dict[tuple[str, int, str], tuple[float, str]] = {}

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return (
            "Search the live internet for up-to-date information, documentation, news, and answers. "
            "Returns ranked titles, URLs, and snippets. Pair with `web_fetch` to read full page content."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query keywords or natural-language question.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results to return (1-10, default 5).",
                },
                "region": {
                    "type": "string",
                    "description": "Optional search market/region hint: 'global' (default) or 'cn'.",
                },
            },
            "required": ["query"],
        }

    def _build_opener(self) -> urllib.request.OpenerDirector:
        if self._proxy_url:
            handler = urllib.request.ProxyHandler({"http": self._proxy_url, "https": self._proxy_url})
        else:
            handler = urllib.request.ProxyHandler({})
        return urllib.request.build_opener(handler)

    def _http_get_text(self, url: str, headers: dict[str, str] | None = None) -> str:
        hdrs = {"User-Agent": _DEFAULT_UA}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        opener = self._build_opener()
        with opener.open(req, timeout=self._timeout) as resp:
            return resp.read(512 * 1024).decode("utf-8", errors="replace")

    def _http_post_json(self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        hdrs = {"User-Agent": _DEFAULT_UA, "Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
        opener = self._build_opener()
        with opener.open(req, timeout=self._timeout) as resp:
            return json.loads(resp.read(512 * 1024).decode("utf-8", errors="replace"))

    # ── Backends ─────────────────────────────────────────────────────

    def _search_tavily(self, query: str, limit: int) -> list[SearchItem]:
        data = self._http_post_json(
            "https://api.tavily.com/search",
            {"api_key": self._tavily_key, "query": query, "max_results": limit},
        )
        items: list[SearchItem] = []
        for r in data.get("results", [])[:limit]:
            items.append(SearchItem(
                title=str(r.get("title") or "").strip(),
                url=str(r.get("url") or "").strip(),
                snippet=_clean_html_text(str(r.get("content") or ""))[:320],
            ))
        return [it for it in items if it.title and it.url]

    def _search_brave(self, query: str, limit: int) -> list[SearchItem]:
        qs = urllib.parse.urlencode({"q": query, "count": limit})
        raw = self._http_get_text(
            f"https://api.search.brave.com/res/v1/web/search?{qs}",
            headers={"Accept": "application/json", "X-Subscription-Token": self._brave_key},
        )
        data = json.loads(raw)
        items: list[SearchItem] = []
        for r in (data.get("web", {}).get("results") or [])[:limit]:
            items.append(SearchItem(
                title=_clean_html_text(str(r.get("title") or "")),
                url=str(r.get("url") or "").strip(),
                snippet=_clean_html_text(str(r.get("description") or ""))[:320],
            ))
        return [it for it in items if it.title and it.url]

    @staticmethod
    def parse_bing_rss(xml_text: str, limit: int) -> list[SearchItem]:
        """Parse Bing RSS XML search response into structured SearchItem objects."""
        root = ET.fromstring(xml_text)
        items: list[SearchItem] = []
        for elem in root.findall(".//item"):
            title = _clean_html_text(elem.findtext("title") or "")
            link = (elem.findtext("link") or "").strip()
            desc = _clean_html_text(elem.findtext("description") or "")[:320]
            if title and link:
                items.append(SearchItem(title=title, url=link, snippet=desc))
            if len(items) >= limit:
                break
        return items

    def _search_bing_rss(self, query: str, limit: int, region: str) -> list[SearchItem]:
        params = {"q": query, "format": "rss"}
        if region == "cn":
            params["mkt"] = "zh-CN"
        qs = urllib.parse.urlencode(params)
        xml_text = self._http_get_text(f"https://www.bing.com/search?{qs}")
        return self.parse_bing_rss(xml_text, limit)

    @staticmethod
    def parse_ddg_html(html_text: str, limit: int) -> list[SearchItem]:
        """Parse DuckDuckGo HTML result blocks."""
        links = re.findall(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            html_text,
            re.IGNORECASE | re.DOTALL,
        )
        snippets = re.findall(
            r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>',
            html_text,
            re.IGNORECASE | re.DOTALL,
        )
        items: list[SearchItem] = []
        for i, (href, raw_title) in enumerate(links[:limit]):
            url = html.unescape(href)
            if "uddg=" in url:
                parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                if parsed.get("uddg"):
                    url = parsed["uddg"][0]
            title = _clean_html_text(raw_title)
            snip = _clean_html_text(snippets[i])[:320] if i < len(snippets) else ""
            if title and url.startswith(("http://", "https://")):
                items.append(SearchItem(title=title, url=url, snippet=snip))
        return items

    def _search_ddg_html(self, query: str, limit: int) -> list[SearchItem]:
        qs = urllib.parse.urlencode({"q": query})
        body = self._http_get_text(f"https://html.duckduckgo.com/html/?{qs}")
        return self.parse_ddg_html(body, limit)

    def _search_wikipedia(self, query: str, limit: int, region: str) -> list[SearchItem]:
        lang = "zh" if (region == "cn" or any("\u4e00" <= c <= "\u9fff" for c in query)) else "en"
        qs = urllib.parse.urlencode({"action": "opensearch", "search": query, "limit": limit, "format": "json"})
        raw = self._http_get_text(
            f"https://{lang}.wikipedia.org/w/api.php?{qs}",
            headers={"User-Agent": "MIA-Personal-Agent/1.0 (https://github.com/Akarin-Akari/MIA_AI)"},
        )
        arr = json.loads(raw)
        if not isinstance(arr, list) or len(arr) < 4:
            return []
        titles, descs, urls = arr[1], arr[2], arr[3]
        return [
            SearchItem(title=str(t), url=str(u), snippet=str(d)[:320])
            for t, d, u in zip(titles, descs, urls)
            if t and u
        ][:limit]

    def _run_search_sync(self, query: str, limit: int, region: str) -> tuple[str, list[SearchItem], list[str]]:
        backends: list[tuple[str, Any]] = []
        if self._tavily_key:
            backends.append(("tavily", lambda: self._search_tavily(query, limit)))
        if self._brave_key:
            backends.append(("brave", lambda: self._search_brave(query, limit)))
        backends.append(("bing_rss", lambda: self._search_bing_rss(query, limit, region)))
        backends.append(("duckduckgo", lambda: self._search_ddg_html(query, limit)))
        backends.append(("wikipedia", lambda: self._search_wikipedia(query, limit, region)))

        errors: list[str] = []
        for backend_name, fn in backends:
            try:
                items = fn()
                if items:
                    return backend_name, items, errors
                errors.append(f"{backend_name}: 0 results")
            except Exception as e:
                logger.debug("web_search backend '%s' failed: %s", backend_name, e)
                errors.append(f"{backend_name}: {type(e).__name__}: {e}")
        return "", [], errors

    async def execute(self, query: str = "", max_results: int = 5, region: str = "global") -> str:
        clean_q = (query or "").strip()
        if not clean_q:
            return "ERROR: 'query' is required for web_search."

        limit = max(1, min(10, int(max_results or 5)))
        reg = "cn" if str(region or "").strip().lower() in ("cn", "zh", "zh-cn") else "global"

        cache_key = (clean_q.lower(), limit, reg)
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
            return cached[1]

        backend, items, errors = await asyncio.to_thread(self._run_search_sync, clean_q, limit, reg)
        if not items:
            err_summary = "; ".join(errors[:3])
            return f"ERROR: web_search found no results for '{clean_q}'. Diagnostics: {err_summary}"

        lines = [f"Web search results for '{clean_q}' (engine={backend}, count={len(items)}):"]
        for idx, item in enumerate(items, 1):
            lines.append(f"\n{idx}. **{item.title}**")
            lines.append(f"   URL: {item.url}")
            if item.snippet:
                lines.append(f"   Snippet: {item.snippet}")
        lines.append("\nTip: Use `web_fetch` with any URL above to read the full page or download a file.")

        formatted = "\n".join(lines)
        if len(self._cache) >= _CACHE_MAX_ENTRIES:
            oldest_key = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
            self._cache.pop(oldest_key, None)
        self._cache[cache_key] = (now, formatted)
        return formatted
