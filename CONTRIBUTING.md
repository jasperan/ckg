# Contributing

Bug reports are most useful with the command, its output, and a repository it happens in. For a wrong map,
say which file you expected.

## Setup

```bash
git clone https://github.com/jasperan/ckg.git && cd ckg
uv sync
uv run ckg map "personalized pagerank"        # ckg on itself
```

## Checks

```bash
uv run ruff check . && uv run ruff format --check src tests hooks benchmarks scripts
uv run mypy
uv run pytest
npm ci --ignore-scripts && npm run typecheck && npm test     # the pi extension
```

Tests against a real database are skipped unless you ask for them:

```bash
CKG_ORACLE_LIVE=1 CKG_ORACLE_DSN=localhost:1521/FREEPDB1 uv run pytest tests/test_oracle_live.py
```

## Where things are

| | |
|---|---|
| `src/ckg/graph/` | Finding files, parsing, resolving calls, history, the cache, the map's text |
| `src/ckg/retrieval/` | Ranking of files, symbols and tests; impact |
| `src/ckg/{cli,mcp,context,report}.py` | The ways in |
| `src/ckg/storage/` | Oracle property graph |
| `hooks/`, `.claude-plugin/`, `commands/`, `skills/` | Claude Code |
| `pi/extensions/ckg/` | pi |

[How it works](docs/how-it-works.md) explains the design.

## Changing the ranking

Every constant was chosen on the `tune` split of [the benchmark](docs/benchmarks.md). A change needs the
numbers before and after on that split:

```bash
uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py fetch
uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py run --split tune --methods ckg --every 4
```

`--every 4` takes a quarter of the instances for a quick look; report the full split. Do not look at the
`verified` split while tuning: it is what makes the published numbers mean something.

A new edge must be one a reader of the code would agree with. Precision matters more than coverage: a wrong
caller costs trust in every right one.
