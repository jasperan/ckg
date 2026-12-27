# ckg

**A code graph for coding agents: where to look, what a change affects, which tests to run.**

[Try the interactive map](https://jasperan.github.io/ckg/) of what a task touches in Flask, Requests and Hono.

[![CI](https://github.com/jasperan/ckg/actions/workflows/ci.yml/badge.svg)](https://github.com/jasperan/ckg/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/jasperan/ckg/main/docs/assets/map-dark.svg">
  <img src="https://raw.githubusercontent.com/jasperan/ckg/main/docs/assets/map-light.svg" alt="A transit-style map of Flask, headed 86 files, read these 3 first, then run these 3 tests. For the task about a session cookie that is not refreshed, three files are numbered 1 to 3, with routes for calls and shared commits to three connected files and three tests.">
</picture>

An agent starts every task by searching for the right files. ckg builds a graph of your code from imports,
calls and git history, ranks it against the task, and hands the agent a short map: before its first step in
Claude Code and pi, through an MCP tool everywhere else. When the change is made, the same graph says what
else uses the code, what still uses something you removed, and which tests to run first.

It runs on your machine, without an API key or an embedding model, and writes nothing into your project.

## Install

Needs Python 3.12+ and git.

```bash
uv tool install git+https://github.com/jasperan/ckg.git
cd your-project
ckg map "session cookie is not refreshed on each request"
```

Or let the [install script](install.sh) install it and connect those of Claude Code, pi and Codex you have:

```bash
curl -fsSL https://raw.githubusercontent.com/jasperan/ckg/main/install.sh | bash
```

With pip: `pip install git+https://github.com/jasperan/ckg.git`. The package called `ckg` on PyPI is a
different project.

Then connect your agent:

| Agent | Command | What it gets |
|---|---|---|
| Claude Code | `claude plugin marketplace add jasperan/ckg && claude plugin install ckg@ckg` | the map on prompts about the code, MCP tools, `/ckg-map`, `/ckg-impact` |
| pi | `pi install git:github.com/jasperan/ckg` | the map on prompts about the code, tools, `/ckg` |
| Codex | `codex mcp add ckg -- ckg mcp` | MCP tools |
| Cursor, VS Code, others | [MCP server `ckg mcp`](docs/integrations.md) | MCP tools |

On Claude Code and pi the first prompt in a project starts building the graph, and prompts after that get
the map. Run `ckg build` once to have it from the start. Each map adds about 1,000 tokens to a prompt;
`CKG_INJECT=0` turns that off everywhere, `/ckg off` in one project in pi.

To remove it: `uv tool uninstall ckg`, `claude plugin uninstall ckg@ckg`, `rm -r ~/.cache/ckg`.

## Use

### `ckg map`: where to look

<!-- slot:map -->
```console
$ ckg map "Session cookie is not refreshed on each request"
### Start here

- `src/flask/sessions.py`
    - L233 `def SessionInterface.should_set_cookie(self, app: Flask, session: SessionMixin) -> bool`
    - L323 `def SecureCookieSessionInterface.open_session(self, app: Flask, request: Request) -> Secure…
- `src/flask/ctx.py`
    - L381 `def AppContext._get_session(self) -> SessionMixin`
    - L154 `def copy_current_request_context(f: F) -> F`
- `src/flask/app.py`
    - L1441 `def Flask.process_response(self, ctx: AppContext, response: Response) -> Response`
    - L1562 `def Flask.request_context(self, environ: WSGIEnvironment) -> AppContext`
  …

### Connected files

- `src/flask/templating.py` (changed with flask/sessions.py; imports, changed 4× with flask/ctx.py)
- `src/flask/views.py` (changed with flask/ctx.py; calls, changed 3× with flask/app.py)
  …

### Tests

- `tests/test_basic.py` (calls, changed 19× with the files above)
- `tests/test_reqctx.py` (calls, changed 3× with the files above)
- `tests/test_testing.py` (calls, changed 9× with the files above)
  …
```
<!-- /slot -->

Paste a whole issue or traceback with `ckg map -`. The map is limited to about 1,200 tokens (`--max-tokens`).
A prompt that is not about the code gets no map.

### `ckg impact`: what a change affects

Say you renamed Click's `format_filename` to `display_filename` and stopped there:

<!-- slot:impact -->
```console
$ ckg impact
Change: src/click/utils.py
        display_filename
        removed: format_filename

Broken: still using what is gone
  src/click/__init__.py                             imports format_filename
  examples/complex/complex/commands/cmd_init.py:13  cli uses format_filename
  src/click/exceptions.py:353                       FileError.__init__ uses format_filename
  src/click/types.py:995                            File.convert uses format_filename
  src/click/types.py:1154                           Path.convert uses format_filename
  src/click/utils.py:144                            _LazyFile.__repr__ uses format_filename
  tests/unit/test_utils/test_format_filename.py:5   test_filename_formatting uses format_filename

Often changed together
  src/click/core.py          in 15 of 45 commits to src/click/utils.py
  src/click/_compat.py       in 12 of 45 commits to src/click/utils.py
  src/click/_termui_impl.py  in 10 of 45 commits to src/click/utils.py
  …

Tests to run
  tests/unit/test_utils/test_format_filename.py   uses something that is gone
  tests/integration/test_utils/test_open_file.py  calls src/click/utils.py
  tests/test_termui.py                            calls src/click/utils.py
  …
```
<!-- /slot -->

It reads the uncommitted diff, down to the functions it touches. Calls are resolved, not matched by name:
`invoke` is a word on 38 lines of Click's source, five functions there call `Context.invoke`, and
`ckg impact --symbol Context.invoke` lists those five. What it cannot see is a call on a parameter without
a type: six of Click's tests call `ctx.invoke` that way.

```bash
ckg impact                                   # working tree against HEAD
ckg impact --since main                      # everything on this branch
ckg impact --since main --tests | xargs -r pytest
```

### `ckg symbol`: one function

`ckg symbol Session.send` prints the definition, its callers and what it calls. All commands are in
`ckg --help`; `impact` and `query` take `--json`.

## Does it find the right files?

<!-- bench:readme -->
On the 500 issues of SWE-bench Verified, given only the issue text, **every file of the real fix is among ckg's first five 76% of the time**. BM25 over the same files reaches 64%, and grep ranked by hits 57%.
<!-- /bench -->

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/jasperan/ckg/main/docs/assets/benchmark-dark.svg">
  <img src="https://raw.githubusercontent.com/jasperan/ckg/main/docs/assets/benchmark-light.svg" alt="Share of issues where every file of the fix is ranked first, in the first 5 and in the first 10, for ckg, BM25 and grep.">
</picture>

<!-- bench:readme-tests -->
Given the files a fix changed, a test the developers changed with it is among the first five in 86% of cases; matching file names manages 59%.
<!-- /bench -->

The benchmark is about finding code, not about solving tasks. An early prototype was tested with agents over
180 runs: they made the first correct edit 13% sooner, solved about as many tasks (34% against 35%), and
cost 6% more ([all of it](docs/benchmarks.md#what-this-does-not-show)). That has not been repeated with this version.

[Methods, other tools' numbers and how to rerun it](docs/benchmarks.md).

## Why this one

There are many ways to give an agent a view of your code. Pick by what you need:

- **Language servers over MCP**, such as [Serena](https://github.com/oraios/serena), resolve references
  with the compiler's precision and can edit by symbol. The agent has to know what to ask for.
- **Search indexes**, such as [RepoMap](https://github.com/SylphxAI/repomap), rank code for a query. By
  its authors' numbers RepoMap finds files somewhat better than ckg ([comparison](docs/benchmarks.md#other-tools)).
- **ckg** joins the code with its git history, and can act before the agent asks: what a task touches, what changes
  together, which tests go with a change, what a diff leaves broken.

## How it works

1. **Parse.** Python with `ast`, TypeScript and JavaScript with tree-sitter. Calls are resolved
   through imports, inheritance, `tsconfig` paths, workspace packages and visible types. A guess is
   labelled “possibly uses”, and only made when a single definition fits.
2. **Read history.** Files that keep changing in the same commits are linked, weighted by how often.
3. **Rank.** BM25 over paths, names and full text, with extra weight for definitions and paths the
   task quotes, then PageRank over the graph. Symbols are ranked inside each file.
4. **Refresh.** Only edited files are parsed again, and only new commits are read.

[More on each step](docs/how-it-works.md).

## Languages

| | Symbols, calls, impact | Found by text and history |
|---|:---:|:---:|
| Python, TypeScript, JavaScript (with JSX) | ✓ | ✓ |
| Go, Rust, Java, Kotlin, C, C++, C#, Ruby, PHP, Swift, Scala and others | | ✓ |

## Limits

- Static analysis does not see reflection, dependency injection, generated code, or which class
  implements a TypeScript interface. "No user found" does not mean there is none.
- The tests listed are the likely ones. Run the full suite before a release.
- History helps only where there is some: a fresh repository gets no co-change links.
- It ranks code. It does not explain or summarize it.

## Oracle AI Database

ckg needs no database. If you have one, `ckg load` stores the graph as a SQL property graph in
[Oracle AI Database 26ai](https://www.oracle.com/database/free/), one domain per project, and
`ckg map` then finds the neighbourhood with `GRAPH_TABLE … MATCH`. The graph is also there for your own SQL:

```sql
-- What can reach save_session in up to three calls?
SELECT DISTINCT caller
FROM GRAPH_TABLE (ckg_code_graph
  MATCH (a) -[c]->{1,3} (b)
  WHERE b.domain = 'flask' AND b.id LIKE '%::SessionInterface.save_session'
  COLUMNS (a.id AS caller, LISTAGG(c.kind, ',') AS kinds))
WHERE REGEXP_LIKE(kinds, '^call(,call)*$');
```

[Setup and more queries](docs/oracle.md).

## Documentation

[Integrations](docs/integrations.md) · [Configuration](docs/configuration.md) ·
[How it works](docs/how-it-works.md) · [Benchmarks](docs/benchmarks.md) ·
[Oracle](docs/oracle.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

MIT licensed.
