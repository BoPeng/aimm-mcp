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

## The tools

**Configure**, as in `aimm configure` ([aimm-configure](https://github.com/BoPeng/aimm-configure)'s
tools): `list_sections`, `show_section`, `guide`, `find_location`, `update_section`,
`remove_section`, `check`, `save` and `discard`, and the tools of the installed plugins, named
`<provider>_<tool>` (`ollama_list_models`, `telegram_find_chat_id`, `unitysvc_find_service`,
`email_check_login`, ...). One section is drafted at a time, and nothing is written until `save`.
A tenant's file never gets a secret, an option the base config locks, or a kind of section the
base does not allow. Results never show a secret.

`save`, and a plugin's tool that acts (e.g. `telegram_send_test`), ask you first:

- if the client supports MCP elicitation, aimm asks you itself, with the diff as the question;
- otherwise the tool returns `confirm_required` with the diff (or the question). The client must
  show it to you and ask; it calls the tool again with `confirmed: true` once you agree. aimm
  takes `confirmed` only for the diff it last returned to that session.

**Read**, without a running monitor: `list_evaluations` (what aimm decided about the listings it
evaluated: notified, rejected or excluded, with the rating and the AI's comment),
`get_listing` (one listing, with its price history) and `preview_digest` (the digest you would
receive, not sent).

**Monitor**, in HTTP mode: `monitor_status`, `pause_monitor`, `resume_monitor`, `search_now`
(moves the scheduled searches forward; what they find shows in `list_evaluations` later),
`check_listing` (what aimm would decide about a listing URL, as `aimm check` does, nothing
recorded or sent) and `get_logs`. `search_now` and `check_listing` are rate-limited, since they
use the marketplaces (Facebook with your own account) and the AI.

Read tools are marked `readOnlyHint`; `save`, the drafting tools, the plugin tools that act,
`search_now` and pausing are not, so your client asks for permission as you set it up.

## stdio: the client starts aimm

```bash
claude mcp add aimm -- aimm mcp                    # Claude Code, the base config
claude mcp add aimm-mine -- aimm mcp --config ~/mine.toml  # your file over config.toml
codex mcp add aimm -- aimm mcp                     # Codex
```

`aimm mcp` edits the base config (`~/.aimm/config.toml`, or `--base PATH`). With
`--config FILE` it edits your own file over it, which is then only read.
`aimm mcp FILE` edits one user's file laid over the read-only base, as
`aimm configure --config FILE` does, and reads that user's listings. stdout carries the
protocol: the log goes to stderr and to the log file.

In Docker, run it in the container, as its user:

```bash
claude mcp add aimm -- docker exec -i -u aimm <container> aimm mcp
codex mcp add aimm -- docker exec -i -u aimm <container> aimm mcp
```

## HTTP: a running monitor

`aimm webui` serves the MCP server at `/mcp` when aimm-mcp is installed, beside the web UI and
sharing its monitor and log (`--no-mcp` turns it off). Without the web UI:

```bash
aimm mcp --http [FILE...] [-r BASE] [--host 127.0.0.1] [--port 8468]
```

runs the monitor as `aimm run` does, with the server at `http://127.0.0.1:8468/mcp`.

The server needs a token, separate from the web UI's sign-in (its cookies and a reverse proxy's
login do not apply). It is generated the first time, in `$AIMM_HOME/mcp-token`
(`~/.aimm/mcp-token` by default), readable by you only. aimm says where the
server is when it starts, and how to connect:

```bash
claude mcp add --transport http aimm http://127.0.0.1:8467/mcp \
  --header "Authorization: Bearer $(cat ~/.aimm/mcp-token)"
```

For Codex, add it to `~/.codex/config.toml` (the token in an environment variable):

```toml
[mcp_servers.aimm]
url = "http://127.0.0.1:8467/mcp"
bearer_token_env_var = "AIMM_MCP_TOKEN"
```

```bash
export AIMM_MCP_TOKEN="$(cat ~/.aimm/mcp-token)"
```

The server listens on 127.0.0.1 by default, where it also checks the `Host` and `Origin`
headers (DNS rebinding). On another address, put it behind a TLS proxy. Delete the token file
and restart aimm for a new token.

With several users (tenants' files), the configure tools take a `tenant` (by default the base
config), and the read tools a `tenant` (by default every tenant). A saved change reaches the
running monitor at once.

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
