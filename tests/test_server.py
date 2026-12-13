import json

import httpx
import pytest
from starlette.testclient import TestClient

from mcp_search.server import Config, build_app, parse_results

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

SEARX = {
    "query": "kubernetes",
    "results": [
        {
            "title": "Kubernetes",
            "url": "https://kubernetes.io/",
            "content": "Production-Grade  Container\nOrchestration",
            "engines": ["duckduckgo", "brave"],
        },
        {"title": "dup", "url": "https://kubernetes.io/", "content": "same url again"},
        {"title": "K8s docs", "url": "https://kubernetes.io/docs/", "content": "x" * 900, "publishedDate": None},
        {"title": "no url"},
    ],
    "suggestions": ["kubernetes tutorial"],
}


def cfg(**over):
    env = {"MCP_BEARER_TOKEN": TOKEN, "SEARXNG_URL": "http://searx.test:8080", "MCP_ALLOWED_HOSTS": "testserver"}
    env.update(over)
    return Config.from_env(env)


class FakeSearx:
    def __init__(self, status=200, body=SEARX):
        self.status, self.body, self.requests = status, body, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def searx():
    return FakeSearx()


@pytest.fixture
def client(searx):
    with TestClient(build_app(cfg(), transport=httpx.MockTransport(searx))) as c:
        yield c


def rpc(client, method, params=None, headers=AUTH, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return client.post("/mcp", headers={**MCP_HEADERS, **headers}, content=json.dumps(body))


def init(client):
    r = rpc(
        client,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
    )
    assert r.status_code == 200, r.text
    return r


def call(client, **arguments):
    init(client)
    r = rpc(client, "tools/call", {"name": "web_search", "arguments": arguments}, id_=2)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_config_refuses_missing_or_short_token():
    with pytest.raises(SystemExit):
        Config.from_env({})
    with pytest.raises(SystemExit):
        Config.from_env({"MCP_BEARER_TOKEN": "short"})


def test_healthz_needs_no_token(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}])
def test_mcp_rejects_bad_token(client, headers):
    r = rpc(client, "tools/list", headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_rejects_unknown_host(searx):
    with TestClient(build_app(cfg(MCP_ALLOWED_HOSTS="mcp.example.test"), transport=httpx.MockTransport(searx))) as c:
        r = rpc(c, "tools/list")
    assert r.status_code == 421


def test_lists_web_search(client):
    init(client)
    r = rpc(client, "tools/list", id_=2)
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    props = tools["web_search"]["inputSchema"]["properties"]
    assert {"query", "max_results", "category", "time_range"} <= set(props)
    assert tools["web_search"]["inputSchema"]["required"] == ["query"]


def test_search_returns_deduplicated_trimmed_results(client, searx):
    result = call(client, query="kubernetes", max_results=5, category="it", time_range="week")
    assert not result.get("isError")
    out = result["structuredContent"]
    assert [r["url"] for r in out["results"]] == ["https://kubernetes.io/", "https://kubernetes.io/docs/"]
    assert out["results"][0]["snippet"] == "Production-Grade Container Orchestration"
    assert len(out["results"][1]["snippet"]) == 500
    assert out["suggestions"] == ["kubernetes tutorial"]
    q = searx.requests[0].url.params
    assert (q["q"], q["format"], q["categories"], q["time_range"]) == ("kubernetes", "json", "it", "week")
    assert searx.requests[0].url.host == "searx.test"


def test_max_results_is_clamped():
    many = {"results": [{"title": str(i), "url": f"https://e.test/{i}"} for i in range(50)]}
    assert len(parse_results("q", many, 3).results) == 3


@pytest.mark.parametrize(
    "fake, message",
    [
        (FakeSearx(status=403), "HTTP 403"),
        (FakeSearx(body=httpx.ConnectError("refused")), "unreachable"),
    ],
)
def test_backend_failures_are_tool_errors(fake, message):
    with TestClient(build_app(cfg(), transport=httpx.MockTransport(fake))) as c:
        result = call(c, query="x")
    assert result["isError"] is True
    assert message in result["content"][0]["text"]


def test_empty_query_is_a_tool_error(client, searx):
    result = call(client, query="   ")
    assert result["isError"] is True
    assert searx.requests == []
