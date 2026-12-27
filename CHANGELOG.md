# Changelog

## 0.4.0 (2026-12-27)

A rewrite of the engine, measured on SWE-bench, and three new ways to use it.

### Added

- `ckg impact`: what uses the changed code, what still uses something you removed or renamed, what usually
  changes with it, and which tests to run. Reads the git diff down to the functions it touches; `--since`,
  `--symbol`, `--tests`, `--json`.
- `ckg symbol`: definition, callers and callees.
- `ckg mcp`: an MCP server with `ckg_map`, `ckg_impact` and `ckg_symbol`, for Codex, Cursor, VS Code and
  other clients. The Claude Code plugin registers it.
- `ckg status`: project, graph and freshness.
- Tests in the structure map, and symbols ranked by what their bodies say.
- Go, Rust, Java, Kotlin, C, C++, C#, Ruby, PHP, Swift, Scala and other source files are found by text and
  history.
- TypeScript: `tsconfig` paths, workspace packages, JSX, dynamic imports, fields and constructor
  properties as receiver types.
- `extends` and `override` edges: a call to a base class method counts as a use of the methods replacing it.
- `reference` edges for uses without a call: a function passed on, a property read, a class in `except`.
- `possible_call` edges for method calls on values of unknown type, shown as "possibly uses".
- `benchmarks/localization.py`: file, symbol and test ranking on SWE-bench against BM25 and grep.

### Changed

- Graphs are cached in `~/.cache/ckg` (`CKG_CACHE_DIR`), not in the project. Old `.ckg/code_graph.json` files
  can be deleted.
- The project is the whole git repository, also when ckg starts in a package of it.
- Whether a prompt gets a map depends on whether it is about the code, not on a list of keywords: "progress bar
  flickers" does, "fix the bug" does not. The `keywordGate` setting is gone.
- Ranking is new: BM25 over paths, names and full text, evidence from quoted paths and identifiers, then
  PageRank. See [benchmarks](docs/benchmarks.md).
- History goes back 5,000 commits instead of 500, and co-changes are weighed by how often each file changes.
- The map has a token budget (`--max-tokens`, 1,200 by default).
- pi: the map is added as a message instead of changing the system prompt, so the prompt cache survives.
  Tools are now `ckg_map`, `ckg_impact`, `ckg_symbol`, `ckg_status` and `ckg_load`.

### Removed

- `ckg inject` is now `ckg map`; the `inject` and `query` requests of `ckg serve` are now `map`.
- The commands `/ckg-inject`, `/ckg-query`, `/ckg-build` and `/ckg-oracle-status`; use `/ckg-map` and
  `/ckg-status`.
- The `ckg-pi` skill; `ckg` covers every agent.

### Fixed

- Warnings of the indexed project's own code no longer appear in ckg's output.
- A `package.json` in the temporary directory no longer makes all of it one project.

Graphs from older versions are rebuilt on first use.

## 0.3.0

Symbols with line numbers in the map, TypeScript and JavaScript, incremental builds, an optional embedding
index, and a long-lived worker for pi.

## 0.2.0

Corrected graph parsing, retrieval and Oracle storage; time limits on every integration; CI.

## 0.1.0 to 0.1.3

First releases: Python graphs, the pi extension, the Claude Code plugin and Oracle property graphs.
