# MCP client configuration

Files for connecting an MCP client to labmux. [docs/mcp.md](../../docs/mcp.md) explains each
form, the approvals and the two tokens; this list says what each file is. Replace `/path/to/` with
your own paths: the `labmux` program inside your virtual environment (`command -v labmux` prints it
while the environment is active) and your `lab.yaml`.

| File | For | Checked |
|---|---|---|
| [`claude-code-stdio.mcp.json`](claude-code-stdio.mcp.json) | Claude Code, `.mcp.json` in a project: Claude Code starts `labmux mcp` | written by `claude mcp add --scope project` (Claude Code 2.1.337), then connected |
| [`claude-code-http.mcp.json`](claude-code-http.mcp.json) | Claude Code, `.mcp.json` for a running `labmux serve --mcp`; the client token comes from the environment variable `LABMUX_MCP_TOKEN` | its entry, added with `claude mcp add-json`, connected (Claude Code 2.1.337) |
| [`claude-desktop.json`](claude-desktop.json) | Claude Desktop, the `mcpServers` entry of `claude_desktop_config.json` | follows the `claude_desktop_config.json` entry shown in Claude Code's MCP documentation; not run in Claude Desktop |
| [`check_client.py`](check_client.py) | any set-up: connects as a client would, lists the tools, reads the lab's status once | run against the demo bench |

The same Claude Code entries from the command line:

```bash
claude mcp add labmux -- /path/to/.venv/bin/labmux mcp -c /path/to/my-lab/lab.yaml --console
```

```bash
claude mcp add --transport http labmux http://127.0.0.1:8765/mcp --header "Authorization: Bearer $(cat /path/to/my-lab/.labmux/mcp-client-token)"
```

To use `claude-code-http.mcp.json`, start `labmux serve --mcp`, then start Claude Code with the
token in its environment:

```bash
LABMUX_MCP_TOKEN="$(cat /path/to/my-lab/.labmux/mcp-client-token)" claude
```

Check a set-up without any model (stdio, then HTTP):

```bash
python check_client.py stdio /path/to/my-lab/lab.yaml
```

```bash
python check_client.py http http://127.0.0.1:8765/mcp /path/to/my-lab/.labmux/mcp-client-token
```

The client token is a credential: keep it out of files that are committed or shared. The
`${LABMUX_MCP_TOKEN}` in `claude-code-http.mcp.json` is a reference to a variable, not a token.
