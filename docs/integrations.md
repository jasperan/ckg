# Integrations

Every integration needs the `ckg` command on your `PATH`:

```bash
uv tool install git+https://github.com/jasperan/ckg.git
```

There are two ways to connect an agent. A **hook** adds the map to prompts about the code, so the agent has it
before its first step. An **MCP server** gives the agent tools it can call. Claude Code and pi get both.

## Claude Code

```bash
claude plugin marketplace add jasperan/ckg
claude plugin install ckg@ckg
```

- **Hook.** On prompts that are about the code, `hooks/before_prompt.py` adds the structure map. It
  waits 8 seconds at most and never builds the graph itself: the first prompt in a project starts a
  background build, and prompts after that get the map.
- **MCP tools.** `ckg_map`, `ckg_impact`, `ckg_symbol`.
- **Commands.** `/ckg-map`, `/ckg-impact`, `/ckg-status`, `/ckg-load`.
- **Skill.** Tells the agent when each is worth calling.

Only want the tools? `claude mcp add ckg -- ckg mcp`.

## pi

```bash
pi install git:github.com/jasperan/ckg
```

The extension adds the map to prompts about the code as a hidden message, which leaves the system prompt, and so
the provider's prompt cache, untouched. It registers `ckg_map`, `ckg_impact`, `ckg_symbol`, `ckg_status`
and `ckg_load`. `/ckg` shows the state, `/ckg off` and `/ckg on` switch the map for the project. The
footer shows `● CKG on`, `○ CKG off` or `◐ CKG no CLI`, and background work while it runs.

## Codex

```bash
codex mcp add ckg -- ckg mcp
```

## Cursor

`.cursor/mcp.json` in the project, or `~/.cursor/mcp.json` for all of them:

```json
{ "mcpServers": { "ckg": { "command": "ckg", "args": ["mcp"] } } }
```

## VS Code

`.vscode/mcp.json`:

```json
{ "servers": { "ckg": { "type": "stdio", "command": "ckg", "args": ["mcp"] } } }
```

## Any other MCP client

Run `ckg mcp` over stdio. The project is the directory the server starts in; when your client starts
servers elsewhere, the agent can pass `root` with each call.

| Tool | Arguments | Returns |
|---|---|---|
| `ckg_map` | `task`, `root?`, `max_tokens?` | files to start with and their symbols, connected files, tests |
| `ckg_impact` | `files?`, `symbols?`, `since?`, `root?` | users, co-changing files, tests; reads the git diff without arguments |
| `ckg_symbol` | `name`, `root?` | definition, callers, callees |

If your agent rarely calls tools on its own, add a line to its instructions file:

```markdown
Before exploring for a task, call `ckg_map` with the task. Before finishing a change, call `ckg_impact`
and run the tests it lists.
```

## Scripts and CI

```bash
ckg impact --since origin/main --tests | xargs -r pytest   # likely tests first
ckg impact --since origin/main --json                                      # for your own tooling
```

A fast first signal on a pull request, not a replacement for the full suite. Fetch enough history
(`fetch-depth: 0` in GitHub Actions): co-changes come from past commits.
