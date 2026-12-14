import ipaddress
import json

import httpx
import pytest
from starlette.testclient import TestClient

from mcp_search.server import Config, build_app

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

ARTICLE = b"""<!doctype html><html><head><title>Raft explained</title></head><body>
<nav><a href="/">Home</a> <a href="/about">About</a> <a href="/login">Log in</a></nav>
<article><h1>Raft explained</h1>
<p>Raft is a consensus algorithm designed to be easy to understand. It is equivalent to Paxos in
fault-tolerance and performance. The difference is that it is decomposed into relatively independent
subproblems, and it cleanly addresses all major pieces needed for practical systems.</p>
<p>A Raft cluster contains several servers; five is a typical number, which allows the system to
tolerate two failures. At any given time each server is in one of three states: leader, follower, or
candidate. See <a href="https://raft.github.io/">the Raft site</a> for the paper.</p>
</article>
<footer>Copyright notice and cookie banner text</footer></body></html>"""

# Hostnames the fake resolver knows. Everything else fails to resolve.
DNS = {
    "public.test": ["93.184.215.14"],
    "other.test": ["2606:4700::1111"],
    "lan.test": ["172.31.255.250"],
    "mixed.test": ["93.184.215.14", "10.255.0.9"],
    "loop.test": ["127.0.0.1"],
    "mapped.test": ["::ffff:10.255.0.9"],
    "cgnat.test": ["100.64.0.5"],
    "meta.test": ["169.254.169.254"],
}


async def fake_resolve(host: str, port: int) -> list[str]:
    # Like getaddrinfo, an address literal resolves to itself.
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    try:
        return DNS[host]
    except KeyError:
        raise OSError("no such host") from None


class FakeWeb:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = str(request.url)
        if key not in self.routes:
            return httpx.Response(404, text="not found", headers={"content-type": "text/plain"})
        return self.routes[key]


@pytest.fixture
def web():
    w = FakeWeb()
    w.routes["https://public.test/raft"] = httpx.Response(200, content=ARTICLE, headers={"content-type": "text/html"})
    return w


def make_client(web, **env_over):
    env = {"MCP_BEARER_TOKEN": TOKEN, "MCP_ALLOWED_HOSTS": "testserver", "MCP_TOOLS": "fetch_page"}
    env.update(env_over)
    cfg = Config.from_env(env)
    return TestClient(build_app(cfg, transport=httpx.MockTransport(web), resolve=fake_resolve))


@pytest.fixture
def client(web):
    with make_client(web) as c:
        yield c


def rpc(client, method, params=None, id_=1, path="/mcp"):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return client.post(path, headers={**MCP_HEADERS, **AUTH}, content=json.dumps(body))


def init(client, path="/mcp"):
    r = rpc(
        client,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
        path=path,
    )
    assert r.status_code == 200, r.text
    return r


def call(client, **arguments):
    init(client)
    r = rpc(client, "tools/call", {"name": "fetch_page", "arguments": arguments}, id_=2)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def error_text(result):
    assert result["isError"] is True, result
    return result["content"][0]["text"]


def test_only_the_configured_tools_are_listed(web):
    with make_client(web) as c:
        init(c)
        names = [t["name"] for t in rpc(c, "tools/list", id_=2).json()["result"]["tools"]]
    assert names == ["fetch_page"]
    with make_client(web, MCP_TOOLS="web_search,fetch_page") as c:
        init(c)
        names = sorted(t["name"] for t in rpc(c, "tools/list", id_=2).json()["result"]["tools"])
    assert names == ["fetch_page", "web_search"]


@pytest.mark.parametrize("tools", ["", "fetch_page,shell", "nope"])
def test_config_refuses_unknown_tools(tools):
    with pytest.raises(SystemExit):
        Config.from_env({"MCP_BEARER_TOKEN": TOKEN, "MCP_TOOLS": tools})


def test_default_tools_are_web_search_only():
    assert Config.from_env({"MCP_BEARER_TOKEN": TOKEN}).tools == {"web_search"}


def test_mcp_path_is_configurable(web):
    with make_client(web, MCP_PATH="/fetch/mcp") as c:
        init(c, path="/fetch/mcp")
        assert rpc(c, "tools/list", path="/mcp").status_code == 404


def test_html_becomes_markdown_without_the_chrome(client, web):
    out = call(client, url="https://public.test/raft")["structuredContent"]
    assert out["status"] == 200
    assert out["title"] == "Raft explained"
    assert out["content_type"] == "text/html"
    assert "consensus algorithm" in out["content"]
    assert "[the Raft site](https://raft.github.io/)" in out["content"]
    assert "cookie banner" not in out["content"]
    assert "Log in" not in out["content"]
    assert out["next_start_index"] is None
    assert web.requests[0].headers["user-agent"].startswith("Mozilla/5.0 (compatible; mcp-fetch/")


def test_long_text_comes_in_parts(client, web):
    web.routes["https://public.test/long"] = httpx.Response(
        200, text="abcdefghij" * 10, headers={"content-type": "text/plain; charset=utf-8"}
    )
    first = call(client, url="https://public.test/long", max_chars=30)["structuredContent"]
    assert first["content"] == "abcdefghij" * 3
    assert first["total_chars"] == 100
    assert first["next_start_index"] == 30
    last = call(client, url="https://public.test/long", max_chars=30, start_index=90)["structuredContent"]
    assert last["content"] == "abcdefghij"
    assert last["next_start_index"] is None
    assert "past the end" in error_text(call(client, url="https://public.test/long", start_index=100))


def test_json_is_returned_as_is(client, web):
    web.routes["https://public.test/api"] = httpx.Response(200, json={"a": 1})
    out = call(client, url="https://public.test/api")["structuredContent"]
    assert json.loads(out["content"]) == {"a": 1}
    assert out["title"] is None


def test_binary_types_are_refused(client, web):
    web.routes["https://public.test/paper.pdf"] = httpx.Response(
        200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"}
    )
    assert "application/pdf is not supported" in error_text(call(client, url="https://public.test/paper.pdf"))


def test_error_pages_are_returned_with_their_status(client):
    out = call(client, url="https://public.test/missing")["structuredContent"]
    assert out["status"] == 404
    assert out["content"] == "not found"


@pytest.mark.parametrize(
    "url, message",
    [
        ("http://lan.test/", "not a public address"),
        ("http://mixed.test/", "not a public address"),
        ("http://loop.test/", "not a public address"),
        ("http://mapped.test/", "not a public address"),
        ("http://cgnat.test/", "not a public address"),
        ("http://meta.test/latest/meta-data/", "not a public address"),
        ("http://[fd12::1]/", "not a public address"),  # literals go through the same check
        ("http://nowhere.test/", "could not resolve"),
        ("file:///etc/passwd", "only http and https"),
        ("ftp://public.test/", "only http and https"),
        ("https://public.test:8443/", "only ports 80 and 443"),
        ("https://user:pw@public.test/", "credentials"),
        ("https:///nohost", "no host"),
        ("http://[::1/", "not a valid URL"),
    ],
)
def test_refused_urls_are_never_requested(client, web, url, message):
    assert message in error_text(call(client, url=url))
    assert web.requests == []


def test_a_redirect_to_the_lan_is_refused(client, web):
    web.routes["https://public.test/go"] = httpx.Response(302, headers={"location": "http://lan.test/admin"})
    assert "not a public address" in error_text(call(client, url="https://public.test/go"))
    assert [str(r.url) for r in web.requests] == ["https://public.test/go"]


def test_redirects_are_followed_and_reported(client, web):
    web.routes["https://public.test/old"] = httpx.Response(301, headers={"location": "/raft"})
    out = call(client, url="https://public.test/old")["structuredContent"]
    assert out["url"] == "https://public.test/raft"
    assert out["title"] == "Raft explained"


def test_redirect_loops_stop(client, web):
    web.routes["https://public.test/a"] = httpx.Response(302, headers={"location": "/b"})
    web.routes["https://public.test/b"] = httpx.Response(302, headers={"location": "/a"})
    assert "redirects" in error_text(call(client, url="https://public.test/a"))
    assert len(web.requests) == 6


def test_large_pages_are_cut_at_the_download_limit(web):
    web.routes["https://public.test/big"] = httpx.Response(200, text="x" * 5000, headers={"content-type": "text/plain"})
    with make_client(web, FETCH_MAX_BYTES="1000") as c:
        out = call(c, url="https://public.test/big")["structuredContent"]
    assert out["truncated_download"] is True
    assert out["total_chars"] == 1000


def test_network_errors_are_tool_errors(web):
    def boom(request):
        raise httpx.ConnectError("refused")

    cfg = Config.from_env({"MCP_BEARER_TOKEN": TOKEN, "MCP_ALLOWED_HOSTS": "testserver", "MCP_TOOLS": "fetch_page"})
    with TestClient(build_app(cfg, transport=httpx.MockTransport(boom), resolve=fake_resolve)) as c:
        assert "ConnectError" in error_text(call(c, url="https://public.test/raft"))


def test_ipv6_public_hosts_are_allowed(client, web):
    web.routes["https://other.test/"] = httpx.Response(200, text="hi", headers={"content-type": "text/plain"})
    assert call(client, url="https://other.test/")["structuredContent"]["content"] == "hi"
