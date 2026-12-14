"""fetch_page: download one public web page and return it as readable text.

The page is turned into markdown by trafilatura, which drops navigation,
footers and ads, so the model gets the article rather than the chrome.

Only public addresses are fetched. Every hop of a redirect is checked: the
host must resolve to global addresses only, on port 80 or 443. That is a
second line of defence. The first is the pod's NetworkPolicy, which allows
egress only to public addresses (homelab-infra apps/mcp-servers), and which
also covers what this check cannot: a DNS answer that changes between the
check and the connection.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import anyio.to_thread
import httpx
import trafilatura
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

log = logging.getLogger("mcp_search.fetch")

USER_AGENT = "Mozilla/5.0 (compatible; mcp-fetch/0.2; +https://github.com/biwbass/mcp-search)"
MAX_REDIRECTS = 5
ALLOWED_PORTS = {80, 443}
DEFAULT_MAX_CHARS = 20_000
MAX_CHARS = 100_000

HTML_TYPES = {"text/html", "application/xhtml+xml"}
# Returned as they are, decoded. Anything else (PDFs, images, archives) is
# refused rather than handed to the model as bytes.
TEXT_TYPES = {"application/json", "application/xml", "application/javascript", "application/x-yaml"}

# host, port -> addresses. Injectable so the tests need no DNS.
Resolver = Callable[[str, int], Awaitable[list[str]]]


async def system_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


@dataclass(frozen=True)
class FetchConfig:
    timeout: float = 20.0
    max_bytes: int = 5_000_000


class FetchResponse(BaseModel):
    url: str = Field(description="The URL the content came from, after any redirects.")
    status: int
    content_type: str
    title: str | None = None
    content: str = Field(description="Page text: markdown for HTML, as served for plain text and JSON.")
    start_index: int
    total_chars: int = Field(description="Length of the whole extracted text.")
    next_start_index: int | None = Field(
        default=None, description="Pass this as start_index to read the next part. Absent at the end."
    )
    truncated_download: bool = Field(
        default=False, description="The page was larger than the download limit; only its start was read."
    )


async def check_url(url: str, resolve: Resolver) -> None:
    """Refuses anything but http(s) to a public host on port 80 or 443."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ToolError("not a valid URL") from None
    if parts.scheme not in ("http", "https"):
        raise ToolError("only http and https URLs can be fetched")
    if parts.username or parts.password:
        raise ToolError("URLs with credentials are not fetched")
    host = parts.hostname
    if not host:
        raise ToolError("the URL has no host")
    port = port or (443 if parts.scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise ToolError("only ports 80 and 443 can be fetched")
    try:
        addrs = await resolve(host, port)
    except OSError:
        raise ToolError("could not resolve the host") from None
    if not addrs:
        raise ToolError("could not resolve the host")
    for addr in addrs:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            # Neither the host nor where it pointed: tool errors are logged.
            raise ToolError("the host is not a public address; only public pages can be fetched")


def _media_type(resp: httpx.Response) -> str:
    return resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _decode(body: bytes, resp: httpx.Response) -> str:
    if resp.charset_encoding:
        try:
            return body.decode(resp.charset_encoding, errors="replace")
        except LookupError:
            pass
    return httpx.Response(200, content=body).text  # charset detection


def _extract_html(body: bytes, url: str) -> tuple[str | None, str]:
    text = trafilatura.extract(
        body,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_comments=False,
        favor_recall=True,
    )
    meta = trafilatura.extract_metadata(body, default_url=url)
    title = meta.title if meta else None
    if not text:
        # Nothing looked like main content (a login wall, an app shell).
        # Give the model the page's visible text rather than nothing.
        tree = trafilatura.load_html(body)
        text = " ".join(tree.text_content().split()) if tree is not None else ""
    return title, text


async def fetch_page(
    url: str,
    max_chars: int,
    start_index: int,
    cfg: FetchConfig,
    resolve: Resolver = system_resolve,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FetchResponse:
    url = url.strip()
    max_chars = max(1, min(max_chars, MAX_CHARS))
    start_index = max(0, start_index)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,application/json;q=0.8,*/*;q=0.1",
    }
    truncated = False
    try:
        async with httpx.AsyncClient(
            timeout=cfg.timeout, transport=transport, follow_redirects=False, headers=headers
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                await check_url(url, resolve)
                async with client.stream("GET", url) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise ToolError(f"HTTP {resp.status_code} redirect without a Location")
                        url = urljoin(url, location)
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in resp.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= cfg.max_bytes:
                            truncated = True
                            break
                    body = b"".join(chunks)[: cfg.max_bytes]
                    break
            else:
                raise ToolError(f"more than {MAX_REDIRECTS} redirects")
    except httpx.TimeoutException:
        raise ToolError(f"timed out after {cfg.timeout:g}s") from None
    except httpx.HTTPError as e:
        log.warning("fetch failed: %s", type(e).__name__)
        raise ToolError(f"fetch failed: {type(e).__name__}") from None

    media = _media_type(resp)
    if resp.status_code >= 400:
        # The body of an error page is still worth showing: it often says
        # why (paywall, rate limit, not found).
        log.info("fetch_page status=%d type=%s", resp.status_code, media)
    if media in HTML_TYPES or (not media and body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))):
        title, text = await anyio.to_thread.run_sync(_extract_html, body, str(resp.url))
    elif media.startswith("text/") or media in TEXT_TYPES or media.endswith(("+json", "+xml")):
        title, text = None, _decode(body, resp)
    else:
        raise ToolError(f"{media or 'unknown content type'} is not supported; only HTML and text pages are")

    total = len(text)
    if start_index >= total and total:
        raise ToolError(f"start_index {start_index} is past the end ({total} characters)")
    part = text[start_index : start_index + max_chars]
    end = start_index + len(part)
    log.info("fetch_page status=%d type=%s bytes=%d chars=%d", resp.status_code, media, len(body), total)
    return FetchResponse(
        url=str(resp.url),
        status=resp.status_code,
        content_type=media,
        title=title,
        content=part,
        start_index=start_index,
        total_chars=total,
        next_start_index=end if end < total else None,
        truncated_download=truncated,
    )
