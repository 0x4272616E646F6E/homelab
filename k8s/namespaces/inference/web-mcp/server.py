"""Stateless Streamable-HTTP MCP server for SearXNG search and clean Markdown fetch.

Stdlib only, so it runs on stock python:alpine with a read-only rootfs.
Speaks MCP streamable-HTTP (POST /mcp) with two read-only tools:
  - web_search: queries the cluster-internal SearXNG instance (JSON API)
  - fetch_url:  fetches a public HTTP(S) URL with SSRF protection and returns
                clean Markdown stripped of scripts, styles, nav, and boilerplate.
"""

import html
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEARXNG_URL = os.environ["SEARXNG_URL"].rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))
SEARCH_TIMEOUT = float(os.environ.get("SEARCH_TIMEOUT", "15"))
FETCH_TIMEOUT = float(os.environ.get("FETCH_TIMEOUT", "20"))
MAX_BODY = 1 << 20
MAX_FETCH_BYTES = 2 << 20
MAX_REDIRECTS = 5
USER_AGENT = "homelab-web-mcp/1.0 (+https://hosted.fail)"

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "web-mcp", "version": "1.0.0"}

TOOLS = [
    {
        "name": "web_search",
        "description": (
            "Search the web via SearXNG for up-to-date documentation, release notes, "
            "issues, and references. Returns titles, URLs, and snippets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "categories": {
                    "type": "string",
                    "description": "Optional SearXNG categories (e.g. 'general', 'it').",
                },
                "time_range": {
                    "type": "string",
                    "enum": ["day", "week", "month", "year"],
                    "description": "Optional recency filter.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 8,
                    "description": "Maximum number of results to return.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "fetch_url",
        "description": (
            "Fetch a public HTTP(S) webpage or documentation file and return clean "
            "Markdown (or plain text/JSON). Strips scripts, styles, navigation, and footers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http:// or https:// URL to fetch."},
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 60000,
                    "default": 16000,
                    "description": "Maximum characters to return.",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
]

log = logging.getLogger("web-mcp")


class ToolError(Exception):
    pass


def validate_public_url(url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ToolError("Only http:// and https:// URLs are allowed")
    host = parsed.hostname
    if not host:
        raise ToolError("URL must include a hostname")
    if host.endswith(".local") or host.endswith(".internal") or host == "localhost":
        raise ToolError(f"Blocked internal hostname: {host}")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ToolError(f"DNS resolution failed for {host}: {exc}") from exc
    if not infos:
        raise ToolError(f"No DNS addresses found for {host}")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            raise ToolError(f"Blocked non-public destination IP for {host}")
    return parsed


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


SAFE_OPENER = urllib.request.build_opener(SafeRedirectHandler())


class MarkdownHTMLParser(HTMLParser):
    SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "header", "iframe", "template"})
    BLOCK_TAGS = frozenset({"p", "div", "section", "article", "main", "blockquote", "tr", "hr"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_pre = False
        self.in_code = False
        self.link_href = None
        self.link_text = []
        self.out = []
        self.title = ""
        self.in_title = False

    def _emit(self, text: str):
        if self.link_href is not None:
            self.link_text.append(text)
        else:
            self.out.append(text)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        attr_map = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            self._emit(f"\n\n{'#' * level} ")
        elif tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag == "li":
            self._emit("\n- ")
        elif tag == "pre":
            self.in_pre = True
            self._emit("\n\n```\n")
        elif tag == "code":
            self.in_code = True
            if not self.in_pre:
                self._emit("`")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "mailto:", "#")):
                self.link_href = href
                self.link_text = []
        elif tag in ("td", "th"):
            self._emit(" | ")
        elif tag in self.BLOCK_TAGS:
            self._emit("\n\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth > 0:
            return
        if tag == "title":
            self.in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n\n")
        elif tag == "pre":
            self.in_pre = False
            self._emit("\n```\n\n")
        elif tag == "code":
            if not self.in_pre:
                self._emit("`")
            self.in_code = False
        elif tag == "a" and self.link_href is not None:
            label = " ".join("".join(self.link_text).split())
            href = self.link_href
            self.link_href = None
            self.link_text = []
            if label:
                self.out.append(f"[{label}]({href})")
            else:
                self.out.append(href)
        elif tag in ("tr", "ul", "ol", "table", "blockquote"):
            self._emit("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip_depth > 0:
            return
        if self.in_pre:
            self._emit(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._emit(collapsed)

    def markdown(self) -> str:
        raw = html.unescape("".join(self.out))
        lines = [line.rstrip() for line in raw.splitlines()]
        text = "\n".join(lines)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        title = " ".join(self.title.split())
        if title and not text.startswith(f"# {title}"):
            return f"# {title}\n\n{text}" if text else f"# {title}"
        return text


def do_web_search(args: dict) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        raise ToolError("query is required")
    limit = int(args.get("limit") or 8)
    limit = max(1, min(20, limit))
    params = {"q": query, "format": "json"}
    if args.get("categories"):
        params["categories"] = str(args["categories"])
    if args.get("time_range"):
        params["time_range"] = str(args["time_range"])
    url = f"{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=SEARCH_TIMEOUT) as resp:
            payload = json.loads(resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise ToolError(f"SearXNG returned HTTP {exc.code}") from exc
    except Exception as exc:
        raise ToolError(f"SearXNG request failed: {exc}") from exc

    results = payload.get("results") or []
    lines = []
    for i, item in enumerate(results[:limit], 1):
        title = " ".join((item.get("title") or "").split()) or "(untitled)"
        href = (item.get("url") or "").strip()
        snippet = " ".join((item.get("content") or "").split())
        if len(snippet) > 320:
            snippet = snippet[:317] + "..."
        lines.append(f"{i}. **{title}**\n   {href}\n   {snippet}")
    if not lines:
        return f"No results found for: {query}"
    return "\n\n".join(lines)


def do_fetch_url(args: dict) -> str:
    url = (args.get("url") or "").strip()
    if not url:
        raise ToolError("url is required")
    max_chars = int(args.get("max_chars") or 16000)
    max_chars = max(500, min(60000, max_chars))
    validate_public_url(url)

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown, text/plain, text/html;q=0.9, application/json;q=0.8",
        },
    )
    try:
        with SAFE_OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
            final_url = resp.geturl()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read(MAX_FETCH_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ToolError(f"Upstream returned HTTP {exc.code} for {url}") from exc
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"Failed to fetch {url}: {exc}") from exc

    truncated_bytes = len(raw) > MAX_FETCH_BYTES
    if truncated_bytes:
        raw = raw[:MAX_FETCH_BYTES]
    text = raw.decode(charset, errors="replace")

    if "html" in ctype or (not ctype and "<html" in text[:1024].lower()):
        parser = MarkdownHTMLParser()
        parser.feed(text)
        parser.close()
        body = parser.markdown()
    else:
        body = text.strip()

    header = f"Source: {final_url}\n\n"
    budget = max(200, max_chars - len(header))
    truncated = truncated_bytes or len(body) > budget
    if len(body) > budget:
        body = body[:budget].rstrip()
    suffix = "\n\n[truncated]" if truncated else ""
    return header + body + suffix


def handle_rpc(msg: dict):
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        ver = req_ver if req_ver in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            if name == "web_search":
                text = do_web_search(arguments)
            elif name == "fetch_url":
                text = do_fetch_url(arguments)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except ToolError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


class MCPHandler(BaseHTTPRequestHandler):
    server_version = "web-mcp"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.info("%s " + fmt, self.address_string(), *args)

    def _send_json(self, code: int, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, code: int):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_empty(405 if self.path == "/mcp" else 404)

    def do_DELETE(self):
        self._send_empty(204 if self.path == "/mcp" else 404)

    def do_POST(self):
        if self.path != "/mcp":
            self._send_empty(404)
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_BODY:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid body size"}})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return

        if isinstance(payload, list):
            responses = [r for r in (handle_rpc(item) for item in payload if isinstance(item, dict)) if r is not None]
            if not responses:
                self._send_empty(202)
            else:
                self._send_json(200, responses)
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return
        resp = handle_rpc(payload)
        if resp is None:
            self._send_empty(202)
        else:
            self._send_json(200, resp)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), MCPHandler)
    log.info("listening on :%d, searxng %s", PORT, SEARXNG_URL)
    server.serve_forever()
