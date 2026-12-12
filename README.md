# aimm-mcp

An [MCP](https://modelcontextprotocol.io) server for
[AI Marketplace Monitor](https://github.com/BoPeng/aimm-core) (aimm), so that
Claude Code, Codex or another MCP client can configure aimm, read what it has found and, while
a monitor runs, control it. The client is the AI: configuring aimm this way needs no `[ai.*]`
section, and uses your own subscription.

```bash
pip install aimm-mcp       # or "aimm-core[ui]", which has it
```

It adds one command to aimm, `aimm mcp`, and the `/mcp` endpoint of `aimm webui`.

| | **stdio**: `aimm mcp [--config FILE]` | **HTTP**: `/mcp` |
| --- | --- | --- |
| Started by | the MCP client, for each session | `aimm webui`, or `aimm mcp --http` |
| Needs a running monitor | no | yes: it runs one |
| Tools | configure and read | configure, read and monitor |
| Sign-in | none (a local process) | a bearer token |
| For | the first setup; editing a config file | "search for X now", "what did you find today?", pause and resume |

## Documentation

Setup and options: **[aimm-mcp on the AI Marketplace Monitor documentation](https://ai-marketplace-monitor.readthedocs.io/en/latest/modular/aimm-mcp/index.html)**.

## For developers

- `aimm_mcp.AimmServer(backend, file=..., http=...)` is the server (the SDK's `MCPServer`);
  `FileBackend` (stdio) reads aimm's records without an engine, `EngineBackend` (HTTP) uses a
  running engine.
- `aimm_mcp.http_mount(engine, log_source, host=...)` gives a `Mount`: `route` (a Starlette
  route at `/mcp`, behind the token) and `lifespan` (the SDK's session manager, which must run
  while the route serves). aimm-webui adds both to its app. `log_source` is anything with the
  web UI's `snapshot(limit, min_level, tenant)`.

```bash
uv venv .venv
uv pip install -p .venv/bin/python --no-sources -e ../aimm-core -e ../aimm-configure -e . \
  pytest pytest-asyncio mypy
.venv/bin/python -m pytest
```

License: AGPL-3.0-or-later.
