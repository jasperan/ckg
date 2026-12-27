---
name: ckg
description: >
  Find the code a task touches and what a change affects, from a local graph of
  imports, calls and git history. Use before exploring an unfamiliar codebase
  for a bug or feature, before editing shared code, and before finishing a
  change to choose which tests to run.
---

# CKG

Needs the `ckg` command (`ckg --version`). The first call in a project builds the
graph, which takes seconds; after that it is refreshed as files change.

If your tools include `ckg_map`, `ckg_impact` and `ckg_symbol`, use those instead
of the commands below. If a "CKG structure map" for this task is already in the
conversation, start from it.

## Where to look

```bash
ckg map "Session.request drops the timeout on redirect"
```

Lists the files to start with and their relevant symbols, the files connected to
them, and tests. Pass the whole issue or traceback when there is one, on stdin
with `ckg map -`. Names, paths and error messages help most. "no map" means the
text names nothing in this code.

The map is a ranking, not an answer. Read the files before trusting it, and
search as usual when it misses.

## What a change affects

```bash
ckg impact                          # uncommitted changes
ckg impact --since main             # everything on this branch
ckg impact --symbol HTTPAdapter.send
ckg impact --tests                  # only the test files, one per line
```

"Broken" lists code that still uses something the change deleted or renamed: fix
those first. "Used by" lists callers; "possibly uses" is a guess from the method
name. "Often changed together" comes from git history: a file there that is
missing from your change is worth a look. The tests are the likely
ones, not all of them; run the full suite when the change is broad.

## One symbol

```bash
ckg symbol HTTPAdapter.send         # definition, callers, callees
```

Python, TypeScript and JavaScript are parsed into symbols and calls. Other
languages are found by their text and history only. Dynamic dispatch, reflection
and generated code are not seen: no callers listed does not prove there are none.
