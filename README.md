# mcp-search

An [MCP](https://modelcontextprotocol.io) server with one tool, `web_search`,
answered by a [SearXNG](https://docs.searxng.org) instance. MCP clients (coding
agents, chat front ends, local LLM tools) use it to search the web without an
API key for a commercial search engine.

The code and image live here. Where it runs, and how it is reached, is in
[homelab-infra](https://github.com/biwbass/homelab-infra), `apps/mcp-servers`.

## The tool

`web_search(query, max_results=5, category="general", time_range=None, language="auto")`

| Argument | |
|---|---|
| `query` | what to search for |
| `max_results` | 1 to 20 |
| `category` | a SearXNG category: `general`, `news`, `it`, `science`, `files`, `images`, `videos`, `music`, `map` |
| `time_range` | `day`, `week`, `month` or `year` |
| `language` | a language code such as `en`, or `auto` |

It returns structured content: the query, a list of results (title, URL,
snippet, published date, engines) and up to five suggested queries. Duplicate
URLs are dropped, and snippets are cut at 500 characters. It does not fetch
the pages.

A failure at SearXNG (unreachable, an HTTP error, not JSON) comes back as a
tool error the model can read, not as a protocol error.

## Running it

Streamable HTTP, stateless, JSON responses, at `/mcp`. `/healthz` answers
`ok` for probes.

| Variable | Default | |
|---|---|---|
| `MCP_BEARER_TOKEN` | (required) | at least 32 characters. Every request but `/healthz` must send `Authorization: Bearer <token>`. The server will not start without it |
| `MCP_ALLOWED_HOSTS` | | comma-separated `Host` header values to accept, such as the public hostname. `localhost:*` and `127.0.0.1:*` are always allowed. Anything else gets 421 (DNS rebinding protection) |
| `SEARXNG_URL` | `http://searxng.search.svc.cluster.local:8080` | SearXNG's base URL. Its `search.formats` must include `json` |
| `SEARXNG_TIMEOUT` | `15` | seconds |
| `HOST`, `PORT` | `0.0.0.0`, `8080` | |

Search queries are not logged: each call logs only its category and result
count.

The image runs as UID 10001, needs no capabilities and writes nothing, so it
works with a read-only root filesystem.

## Connecting a client

Give the client the URL and the header. For example, in a client that takes a
JSON config:

```json
{
  "mcpServers": {
    "web-search": {
      "type": "http",
      "url": "https://mcp.jordanthomas.site/mcp",
      "headers": { "Authorization": "Bearer ${MCP_SEARCH_TOKEN}" }
    }
  }
}
```

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests drive the real Streamable HTTP app with a fake SearXNG, so they
cover the token check, the Host check, the tool schema and the error paths.

Dependencies are pinned in `uv.lock`. The image installs from
`requirements.txt`, the same pins with hashes. After changing dependencies,
regenerate it (CI fails if it is stale):

```bash
uv lock
uv export --frozen --no-dev --no-emit-project --no-header --format requirements-txt -o requirements.txt
```

To try the image locally:

```bash
docker build -t mcp-search:dev .
docker run --rm -p 127.0.0.1:8080:8080 --read-only \
  -e MCP_BEARER_TOKEN="$(openssl rand -hex 32)" \
  -e SEARXNG_URL=http://host.docker.internal:8888 mcp-search:dev
```

## CI

`.github/workflows/ci.yml`, on the org's self-hosted runners:

- **check** (every PR and push): the lockfile and `requirements.txt` are
  current, ruff, pytest.
- **image** (main only): builds `registry.jordanthomas.site/mcp-search:<short
  sha>` for arm64 and pushes it. Never `:latest`.
- **release** (main only): opens the image-tag bump PR in homelab-infra. It
  skips until the bump App is configured for this repo (homelab-infra#234);
  until then, bump the `image:` line by hand.
