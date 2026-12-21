"""Built-in native web fetch & file download tool (`web_fetch`) with SSRF & permission guards.

Architecture inspired by Claude Code & OpenCode WebFetch:
- Strict URL validation (`http://` / `https://` only, strips userinfo credentials)
- Full SSRF protection: resolves DNS and blocks loopback, private RFC1918, link-local,
  cloud metadata (169.254.169.254), and IPv6 local ranges on BOTH initial URL and EVERY redirect hop
- Clean HTML-to-Markdown extraction (strips scripts/styles/nav/footer/svg)
- 15-minute in-memory TTL cache for read fetches (max 64 entries)
- Optional `save_to` file download mode governed by MIA's 4-tier PermissionController
  (readonly blocks writes, workspace-write jails to workspace, full-audited requires
  Self-Verifier pre-audit, unrestricted allows any path within size cap)
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from app.security.permissions import PermissionController
from app.tools.base import BaseTool
from app.tools.bash import POLICY_BLOCKED_PREFIX, BashTool

logger = logging.getLogger(__name__)

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_MAX_REDIRECTS = 5
_MAX_READ_BYTES = 2 * 1024 * 1024       # 2 MiB for online page reading
_MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MiB for file downloads
_CACHE_TTL_SECONDS = 900                # 15 minutes
_CACHE_MAX_ENTRIES = 64


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic redirects so every hop is independently SSRF-checked."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HTMLToMarkdownParser(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown extractor stripping boilerplate tags."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "canvas", "nav", "footer"})
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "main", "tr", "blockquote", "hr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_pre = False
        self._in_code = False
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self.title = ""
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        attr_map = dict(attrs)
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(t[1])
            self._parts.append(f"\n\n{'#' * level} ")
        elif t == "br":
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")
        elif t == "pre":
            self._in_pre = True
            self._parts.append("\n```\n")
        elif t == "code" and not self._in_pre:
            self._in_code = True
            self._parts.append("`")
        elif t == "a":
            href = (attr_map.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self._link_href = href
                self._link_text = []
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return

        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")
        elif t == "pre":
            self._in_pre = False
            self._parts.append("\n```\n")
        elif t == "code" and self._in_code:
            self._in_code = False
            self._parts.append("`")
        elif t == "a" and self._link_href:
            label = " ".join("".join(self._link_text).split())
            if label:
                self._parts.append(f"[{label}]({self._link_href})")
            self._link_href = None
            self._link_text = []
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title += data
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_pre:
            self._parts.append(data)
        else:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
            if cleaned:
                self._parts.append(cleaned)

    def get_markdown(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_markdown(html_text: str) -> tuple[str, str]:
    """Convert raw HTML into (page_title, clean_markdown)."""
    parser = _HTMLToMarkdownParser()
    parser.feed(html_text)
    parser.close()
    title = " ".join(html.unescape(parser.title).split())
    return title, parser.get_markdown()


_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_LOCAL_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa")


def validate_public_url(url: str) -> tuple[str | None, str | None]:
    """Validate URL scheme, strip credentials, and enforce SSRF IP blocking.

    Compatible with macOS/Linux TUN Fake-IP transparent proxies (198.18.0.0/15):
    - Literal 198.18.x.x URLs are still blocked.
    - Public FQDNs resolved via local TUN DNS to 198.18.0.0/15 are permitted while
      all RFC1918, loopback, link-local/metadata, ULA, and local hostnames remain strictly blocked.

    Returns:
        (normalized_url, None) if safe; (None, error_reason) if blocked.
    """
    raw = (url or "").strip()
    if not raw:
        return None, "URL must be a non-empty string."

    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None, f"URL scheme '{scheme or '(none)'}' is forbidden; only http/https are allowed."

    if parsed.username or parsed.password:
        return None, "URLs with embedded credentials (user:pass@host) are forbidden."

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return None, "URL is missing a valid hostname."

    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(_LOCAL_HOST_SUFFIXES):
        return None, f"SSRF guard blocked local hostname '{hostname}'."

    # Check literal IP or resolve DNS to verify all target IPs are globally routable
    ips_to_check: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    is_literal_ip = False
    try:
        ips_to_check.append(ipaddress.ip_address(hostname))
        is_literal_ip = True
    except ValueError:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
            for info in infos:
                ip_str = info[4][0].split("%", 1)[0]
                ips_to_check.append(ipaddress.ip_address(ip_str))
        except socket.gaierror as e:
            return None, f"DNS resolution failed for '{hostname}': {e}"

    if not ips_to_check:
        return None, f"Could not resolve any IP address for '{hostname}'."

    is_public_fqdn = (not is_literal_ip) and ("." in hostname)
    for ip in ips_to_check:
        # Allow local TUN Fake-IP (RFC 2544 198.18.0.0/15) ONLY for public domain names
        if is_public_fqdn and isinstance(ip, ipaddress.IPv4Address) and ip in _TUN_FAKE_IP_NET:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return None, f"SSRF guard blocked non-public IP '{ip}' resolved from '{hostname}'."

    normalized = urllib.parse.urlunsplit((scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
    return normalized, None


class WebFetchTool(BaseTool):
    """Built-in web page reader (HTML -> Markdown) and permission-aware file downloader."""

    def __init__(
        self,
        *,
        workspace_dir: str = ".",
        timeout_seconds: int = 15,
        proxy_url: str = "",
        permission_controller: PermissionController | None = None,
        verifier: Any = None,
    ) -> None:
        self._workspace_root = Path(workspace_dir).resolve()
        self._timeout = max(3, int(timeout_seconds))
        self._proxy_url = (proxy_url or "").strip()
        self._permissions = permission_controller or PermissionController("readonly")
        self._verifier = verifier
        self._cache: dict[str, tuple[float, str]] = {}

    @property
    def name(self) -> str:
        return "web_fetch"

    @property
    def description(self) -> str:
        return (
            "Fetch a public web page (automatically converted to clean Markdown) or download a remote file "
            "when `save_to` is specified. Protected by strict SSRF guards; saving files to disk obeys the "
            "active permission tier (readonly blocks disk writes, workspace-write jails to workspace, "
            "full-audited requires Self-Verifier review, unrestricted allows any path)."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch or download.",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Max characters of extracted text to return (default 4500, max 40000).",
                },
                "save_to": {
                    "type": "string",
                    "description": (
                        "Optional local file path to save the downloaded content/file to. "
                        "Omit when only reading a web page."
                    ),
                },
            },
            "required": ["url"],
        }

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[Any] = [_NoRedirectHandler()]
        if self._proxy_url:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy_url, "https": self._proxy_url}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)

    def _fetch_bytes_sync(self, url: str, max_bytes: int) -> tuple[str, int, str, bytes, bool]:
        """Fetch URL following up to _MAX_REDIRECTS hops with per-hop SSRF validation."""
        current_url = url
        opener = self._build_opener()

        for _ in range(_MAX_REDIRECTS + 1):
            safe_url, err = validate_public_url(current_url)
            if err or not safe_url:
                raise PermissionError(err or "Blocked URL")

            req = urllib.request.Request(
                safe_url,
                headers={
                    "User-Agent": _DEFAULT_UA,
                    "Accept": "text/markdown, text/html, application/json, text/plain;q=0.9, */*;q=0.5",
                },
            )
            try:
                with opener.open(req, timeout=self._timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    content_type = str(resp.headers.get("Content-Type", "application/octet-stream"))
                    data = resp.read(max_bytes + 1)
                    truncated = len(data) > max_bytes
                    if truncated:
                        data = data[:max_bytes]
                    return safe_url, status, content_type, data, truncated
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308):
                    location = e.headers.get("Location")
                    if not location:
                        raise
                    current_url = urllib.parse.urljoin(safe_url, location)
                    continue
                raise

        raise RuntimeError(f"Too many redirects (>{_MAX_REDIRECTS}) while fetching '{url}'.")

    def _resolve_download_path(self, save_to: str) -> tuple[Path | None, str | None]:
        """Validate `save_to` path against active permission mode."""
        raw = (save_to or "").strip()
        if not raw:
            return None, None

        mode = self._permissions.mode
        if mode == "readonly":
            return None, (
                f"{POLICY_BLOCKED_PREFIX} [readonly] Saving downloaded files ('{raw}') is disabled "
                "in readonly mode. Switch to workspace-write or higher via `/perm`."
            )

        if mode == "workspace-write":
            if raw.startswith("~"):
                return None, f"{POLICY_BLOCKED_PREFIX} [workspace-write] Home path '{raw}' is outside workspace."
            candidate = Path(raw) if Path(raw).is_absolute() else (self._workspace_root / raw)
            resolved = candidate.resolve()
            if resolved != self._workspace_root and self._workspace_root not in resolved.parents:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [workspace-write] Target '{raw}' resolves outside "
                    f"workspace '{self._workspace_root}'."
                )
            if BashTool._is_sensitive_path(raw, resolved, self._workspace_root):
                return None, f"{POLICY_BLOCKED_PREFIX} [workspace-write] Writing to sensitive file '{raw}' is forbidden."
            return resolved, None

        # full-audited or unrestricted -> resolve full path (supports ~ expansion)
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = self._workspace_root / target
        return target.resolve(), None

    @staticmethod
    def _atomic_write_bytes_sync(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".download.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    async def execute(self, url: str = "", max_chars: int = 4500, save_to: str = "") -> str:
        clean_url = (url or "").strip()
        if not clean_url:
            return "ERROR: 'url' is required for web_fetch."

        limit_chars = max(500, min(40000, int(max_chars or 4500)))
        save_path_str = (save_to or "").strip()

        # Pre-check download permission & Self-Verifier audit BEFORE hitting network for writes
        target_path: Path | None = None
        if save_path_str:
            target_path, path_err = self._resolve_download_path(save_path_str)
            if path_err or target_path is None:
                return path_err or f"{POLICY_BLOCKED_PREFIX} Invalid download target."

            if self._permissions.mode == "full-audited":
                if self._verifier is None:
                    return (
                        f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier is required to audit "
                        "file downloads in full-audited mode."
                    )
                audit = await self._verifier.audit_action(
                    action_type="web_fetch_download",
                    target=f"download {clean_url} -> {target_path}",
                    detail=f"workspace={self._workspace_root}",
                )
                if not audit.approved:
                    return (
                        f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier rejected download "
                        f"(risk={audit.risk_level}): {audit.reason}"
                    )

        # Serve from 15-minute TTL cache when in pure read mode
        now = time.monotonic()
        if not save_path_str:
            cached = self._cache.get(clean_url)
            if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
                text = cached[1]
                return text[:limit_chars] + ("\n... [truncated]" if len(text) > limit_chars else "")

        max_bytes = _MAX_DOWNLOAD_BYTES if save_path_str else _MAX_READ_BYTES
        try:
            final_url, status, content_type, data, truncated = await asyncio.to_thread(
                self._fetch_bytes_sync, clean_url, max_bytes,
            )
        except PermissionError as e:
            return f"{POLICY_BLOCKED_PREFIX} {e}"
        except urllib.error.HTTPError as e:
            return f"ERROR: HTTP {e.code} while fetching '{clean_url}': {e.reason}"
        except Exception as e:
            return f"ERROR: web_fetch failed for '{clean_url}': {type(e).__name__}: {e}"

        # Download mode: write atomically to target path
        if target_path is not None:
            if truncated:
                return (
                    f"ERROR: Remote file exceeds maximum download limit "
                    f"({_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MiB) and was not saved."
                )
            await asyncio.to_thread(self._atomic_write_bytes_sync, target_path, data)
            sha256 = hashlib.sha256(data).hexdigest()[:16]
            return (
                f"File downloaded and saved successfully to {target_path}.\n"
                f"Source: {final_url}\n"
                f"Content-Type: {content_type} | Size: {len(data):,} bytes | SHA256: {sha256}..."
            )

        # Read mode: convert HTML to clean Markdown or decode text/JSON
        ct_lower = content_type.lower()
        if "html" in ct_lower:
            raw_html = data.decode("utf-8", errors="replace")
            title, md = html_to_markdown(raw_html)
            header = f"# {title}\nURL: {final_url}\n\n" if title else f"URL: {final_url}\n\n"
            formatted = header + (md or "(no readable text extracted)")
        elif any(k in ct_lower for k in ("text/", "json", "xml", "javascript", "yaml", "markdown")):
            decoded = data.decode("utf-8", errors="replace")
            formatted = f"URL: {final_url}\nContent-Type: {content_type}\n\n{decoded}"
        else:
            return (
                f"Fetched binary resource ({content_type}, {len(data):,} bytes) from {final_url}. "
                "Provide `save_to` (under workspace-write or higher permission tier) to download it to disk."
            )

        if truncated:
            formatted += "\n\n... [response body capped at 2 MiB]"

        if len(self._cache) >= _CACHE_MAX_ENTRIES:
            oldest_key = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
            self._cache.pop(oldest_key, None)
        self._cache[clean_url] = (now, formatted)

        if len(formatted) > limit_chars:
            return formatted[:limit_chars] + f"\n\n... [truncated {len(formatted) - limit_chars} chars]"
        return formatted
