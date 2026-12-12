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

## What it provides

- [Command `aimm mcp`](commands.md): the tools it offers, and how a client starts it (stdio) or connects to a running monitor (HTTP)
