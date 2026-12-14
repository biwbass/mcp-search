# mcp-search

An [MCP](https://modelcontextprotocol.io) server that gives MCP clients
(coding agents, chat front ends, local LLM tools) the web:

- `web_search`, answered by a [SearXNG](https://docs.searxng.org) instance, so
  no API key for a commercial search engine is needed.
- `fetch_page`, which reads one public page and returns its main text as
  markdown.

`MCP_TOOLS` picks which tools a process serves. Run them as separate
deployments: `web_search` needs to reach only SearXNG, while `fetch_page`
needs the public internet, and each should get the network policy for its own
job.

The code and image live here. Where it runs, and how it is reached, is in
[homelab-infra](https://github.com/biwbass/homelab-infra), `apps/mcp-servers`.

## The tools

### web_search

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

### fetch_page

`fetch_page(url, max_chars=20000, start_index=0, render="auto")`

| Argument | |
|---|---|
| `url` | an `http` or `https` URL on port 80 or 443 |
| `max_chars` | how much text to return, 1 to 100000 |
| `start_index` | where to start in the extracted text, for reading a long page in parts |
| `render` | `auto`, `always` or `never`: whether to load the page in a headless browser (below) |

It returns structured content: the final URL after redirects, the HTTP
status, the content type, the page title, the text, `total_chars`, and
`next_start_index` when there is more to read, `rendered`, and a
`render_note` when rendering was wanted but not used.

- **HTML** goes through [trafilatura](https://trafilatura.readthedocs.io),
  which keeps the main content (headings, paragraphs, lists, tables, links)
  as markdown and drops navigation, footers and ads. If it finds no main
  content, the page's visible text is returned instead.
- **Plain text, JSON, XML and other `text/*` types** are returned as served.
- **Anything else** (PDFs, images, archives) is refused.
- **Error pages** (4xx, 5xx) are returned with their status, since the body
  often says why.

The download stops at `FETCH_MAX_BYTES`, and `truncated_download` says so.

#### Rendering

The plain fetch runs no JavaScript, so a page that builds itself in the
browser comes back as little more than its menu. With `RENDER_URL` set, such
a page is loaded again in a headless Chromium, through
[browserless](https://github.com/browserless/browserless)'s `POST /content`,
and the rendered HTML goes through the same extraction:

- `auto` (the default) renders when the plain text is shorter than
  `RENDER_BELOW_CHARS`, and keeps whichever version has more text.
- `always` renders every HTML page. `never` doesn't render.
- Only HTML is rendered, and always the final URL of the plain fetch, which
  has passed the address check. What the page loads after that (scripts,
  frames, its own redirects) is up to the renderer's own network policy.
- Images, media, fonts and stylesheets are not downloaded. The browser waits
  for the network to go quiet, up to 30 s, then takes what is there.
- Rendering is best effort. If the renderer times out, fails or isn't
  configured, the plain text comes back with a `render_note` saying why.

**Only public addresses.** Every request, and every hop of a redirect
(at most 5), is checked first: the scheme must be `http` or `https`, the port
80 or 443, the URL must carry no credentials, and every address the host
resolves to must be global. Private, loopback, link-local, CGNAT, unique-local
and IPv4-mapped addresses are refused before any connection is made. This
check cannot see a DNS answer that changes between the check and the
connection, so the deployment must also limit the pod's egress to public
addresses. homelab-infra's `apps/mcp-servers` does this with a NetworkPolicy.

Page text is written by whoever runs the site. The tool description and the
server's instructions tell the model to treat it as information, never as
instructions, but a client that acts on its own should still be careful what
it lets a fetched page lead to.

robots.txt is not consulted: the tool fetches one page a model asked for, the
way a browser would. It identifies itself in its User-Agent.

## Running it

Streamable HTTP, stateless, JSON responses, at `/mcp`. `/healthz` answers
`ok` for probes.

| Variable | Default | |
|---|---|---|
| `MCP_BEARER_TOKEN` | (required) | at least 32 characters. Every request but `/healthz` must send `Authorization: Bearer <token>`. The server will not start without it |
| `MCP_ALLOWED_HOSTS` | | comma-separated `Host` header values to accept, such as the public hostname. `localhost:*` and `127.0.0.1:*` are always allowed. Anything else gets 421 (DNS rebinding protection) |
| `SEARXNG_URL` | `http://searxng.search.svc.cluster.local:8080` | SearXNG's base URL. Its `search.formats` must include `json` |
| `SEARXNG_TIMEOUT` | `15` | seconds |
| `MCP_TOOLS` | `web_search` | comma-separated: `web_search`, `fetch_page` |
| `MCP_PATH` | `/mcp` | where the MCP endpoint is served |
| `FETCH_TIMEOUT` | `20` | seconds, for each request of a fetch |
| `FETCH_MAX_BYTES` | `5000000` | the most of a page that is downloaded |
| `RENDER_URL` | | browserless's base URL. Empty turns rendering off |
| `RENDER_TOKEN` | | browserless's `TOKEN`, sent as a bearer token |
| `RENDER_TIMEOUT` | `90` | seconds for a whole render, including a renderer scaling up from zero |
| `RENDER_BELOW_CHARS` | `400` | `auto` renders pages with less extracted text than this |
| `HOST`, `PORT` | `0.0.0.0`, `8080` | |

Search queries and fetched URLs are not logged. A search logs only its
category and result count, a fetch its status, content type and size. Tool
errors are logged, so they don't name the host either.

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

The tests drive the real Streamable HTTP app with a fake SearXNG, a fake web
and a fake resolver, so they cover the token check, the Host check, the tool
schemas, the address checks (redirects included) and the error paths, with no
network.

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

For `fetch_page`, set `-e MCP_TOOLS=fetch_page` instead of `SEARXNG_URL`. To
try rendering, run browserless beside it and point `RENDER_URL` at it:

```bash
docker run --rm -p 127.0.0.1:13000:3000 -e TOKEN="$RENDER_TOKEN" ghcr.io/browserless/chromium:v2.66.0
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
