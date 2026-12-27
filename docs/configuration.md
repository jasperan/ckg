# Configuration

ckg works without any. Graphs are cached in `~/.cache/ckg/`, one directory per project; `ckg status` prints
which. Delete them at any time. Caches of projects that no longer exist are removed by the next build.

The project is the git repository around the current directory, also inside a package of a monorepo, so that
users in other packages are found. Without git it is the nearest directory with a `pyproject.toml` or
`package.json`. `--root` overrides both.

## Per project or globally

Settings live in `.ckg/pi.json` in a project, or in `~/.config/ckg/pi.json` for all of them; the project file
wins. ckg creates the project file only when you use `/ckg on` or `/ckg off` in pi. pi reads every key, the
Claude Code hook reads `inject` and `semantic` of the project file.

| Key | Default | Meaning |
|---|---|---|
| `inject` | `true` | Add the map to prompts about the code |
| `autoBuild` | `true` | Build a missing graph in the background |
| `semantic` | `false` | Use the embedding index when no words match |
| `injectTimeoutMs` | `6000` | How long a prompt may wait for the map (1000 to 30000) |

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `CKG_INJECT` | | `0` turns the map on prompts off, whatever the files say |
| `CKG_AUTOBUILD` | | `0` stops pi from building graphs in the background |
| `CKG_CLI` | | Path of the `ckg` command for the hook and the pi extension |
| `CKG_CACHE_DIR` | `$XDG_CACHE_HOME/ckg` or `~/.cache/ckg` | Where graphs are cached |
| `CKG_SEMANTIC` | | `1` builds and uses the embedding index |
| `CKG_EMBED_MODEL` | backend's default | Embedding model name |
| `CKG_SKIP_POSTINSTALL`, `CKG_SKIP_SETUP` | | `1` stops the npm package and the pi extension from setting up Python |

The `CKG_ORACLE_*` variables are in [Oracle AI Database](oracle.md).

## Embeddings

Not needed, and not used in the [benchmarks](benchmarks.md). They help in one case: a prompt that shares
no word with the code, such as "throttle traffic" for a rate limiter. Install a backend next to ckg and
build the index:

```bash
uv tool install --with fastembed git+https://github.com/jasperan/ckg.git
ckg build --semantic
```

The model runs locally and is consulted only when word matching finds nothing.

## Which files are indexed

Tracked and untracked source files that `.gitignore` does not exclude, up to 1 MB each. Outside git, the
usual vendor and build directories are skipped. Minified and generated files (`*.min.js`, `*_pb2.py`)
are left out.
