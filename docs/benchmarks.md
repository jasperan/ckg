# Benchmarks

The question: given only the text of a GitHub issue, which files does the fix touch? Each issue of
[SWE-bench](https://www.swebench.com/) comes with the repository as it was, and the fix that was merged.

## Files

SWE-bench Verified, 500 issues from 12 Python projects. *Acc@k* counts an issue when **all** files the fix
changed are among the first k, *Hit@k* when at least one is.

<!-- bench:ranking -->
| | Acc@1 | Acc@3 | Acc@5 | Acc@10 | Hit@1 | Hit@5 | MRR |
|---|--:|--:|--:|--:|--:|--:|--:|
| **ckg** | **51.4** | **69.8** | **76.2** | **85.2** | **59.0** | **84.2** | **0.70** |
| BM25 | 36.2 | 55.0 | 64.0 | 75.4 | 42.8 | 72.0 | 0.56 |
| grep, ranked by hits | 31.2 | 49.4 | 57.4 | 63.8 | 37.8 | 63.8 | 0.49 |
<!-- /bench -->

All methods see the same source files at the same commit, and the same text. The tests of a fix are not counted as
files to find, so all of them rank test files last or low.

- **BM25** is `rank-bm25` over the path and whole text of each file, with identifiers split into words.
- **grep** searches for the identifiers of the issue as whole words, and ranks files by how many different ones they
  contain.

### Other tools

[RepoMap](https://github.com/SylphxAI/repomap), a search engine for code, publishes higher numbers on the same 500 issues:
Acc@1, @5 and @10 of 53.6, 80.6 and 87.4 for version 2.0, and 34.6, 63.0 and 72.4 for Semble. Those are its authors'
measurements, with their own rules for which files count, not repeated here. If all you need is a search, it is the
better one.

aider's repository map, given the words of an issue as the names mentioned in a chat, has all files in its first five
for 10% of the issues ([results](../benchmarks/results/verified-aider.json)). It is made to give a chat an overview, not
to search, so it is not in the table.

### By repository

Acc@5, in percent:

<!-- bench:repositories -->
| Repository | Issues | ckg | BM25 | grep |
|---|--:|--:|--:|--:|
| django/django | 231 | 77 | 69 | 63 |
| sympy/sympy | 75 | 77 | 56 | 51 |
| sphinx-doc/sphinx | 44 | 59 | 48 | 30 |
| matplotlib/matplotlib | 34 | 76 | 56 | 47 |
| scikit-learn/scikit-learn | 32 | 97 | 84 | 91 |
| astropy/astropy | 22 | 77 | 64 | 59 |
| pydata/xarray | 22 | 73 | 45 | 59 |
| pytest-dev/pytest | 19 | 79 | 79 | 58 |
| pylint-dev/pylint | 10 | 40 | 40 | 10 |
| psf/requests | 8 | 100 | 88 | 75 |
| mwaskom/seaborn | 2 | 100 | 100 | 50 |
| pallets/flask | 1 | 100 | 0 | 100 |
<!-- /bench -->

## The map

<!-- bench:map -->
The map names 91% of the files a fix changed. It lists 16 files on average, in 920 tokens (median, at four characters each), and shows a function the fix changed in 71% of the cases that changed one.
<!-- /bench -->

## Tests

Is one of the first k tests one that the fix's authors changed?

<!-- bench:tests -->
| Given | Hit@1 | Hit@3 | Hit@5 |
|---|--:|--:|--:|
| the issue text only (`ckg map`) | 55.0 | 76.4 | 83.9 |
| the changed files (`ckg impact FILE`) | 66.0 | 79.9 | 85.9 |
| the changed functions (`ckg impact`) | 68.4 | 80.9 | 85.7 |
| the changed files, matching file names only | 48.3 | 55.5 | 58.8 |
<!-- /bench -->

## What makes the difference

Measured on the tuning split:

- **Definitions and quoted paths.** The step from BM25 to ckg comes mostly from giving weight to where a name is defined,
  to paths and names over body text, and to the first line of the issue.
- **The graph** adds one to two points to file ranking, which is within the noise. It is there for what words
  cannot find: callers, connected files, co-changes and tests.
- **Deep history.** Reading 5,000 commits instead of 500 took test selection from co-changes alone from 52% to 80% (Hit@5).

## How the numbers were made

Two splits without overlap:

- **tune**: 299 SWE-bench issues that are not in Verified, spread evenly over the same 12 projects. (It was 300; the
  fix of one adds files only.) Every constant and design choice was made on these.
- **verified**: all 500 issues of Verified. Scored once, after the code was frozen, and published as it came out.

Dataset revisions are pinned in the script, and the results with the rank of every file are in
[`benchmarks/results`](../benchmarks/results). To rerun, with about 6 GB of disk:

```bash
uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py fetch
uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py run \
    --split tune --methods ckg,bm25,grep,names --jobs 8 --output results.json
python benchmarks/report.py results.json     # writes the tables on this page
```

## What this does not show

- **Python only.** SWE-bench has no TypeScript. Ranking works on the same words and history there, but there
  is no number for it here.
- **Same projects.** Both splits come from the same 12 projects, so constants may suit them better than others.
- **Popular projects.** Django alone is almost half of Verified. Your repository may be more like one of
  the harder rows in the table.
- **Issue texts, not prompts.** Issues are longer than what people type. With only the title of the issue,
  Acc@5 on the tuning split falls from 65% to 60%.
- **Not whether an agent does better.** Finding files is one part of a task. An early prototype was tested with
  agents over 180 runs: the first correct edit came 13% sooner, while the share of solved tasks did not change
  (35% without, 34% with). The share of the right files that were edited stayed the same (0.66 and 0.67), more
  other files were edited with them (precision fell from 0.58 to 0.52), and cost rose 6%. The raw data is not public. That has not been repeated with this version.

## Speed

On a busy cloud VM, on Django (3,053 files, 39,513 symbols, 5,000 commits): 12 s for the first build with 8 parser
processes, 8 s after editing a file, 2 to 3 s for a map when nothing changed. Flask (86 files) takes about a second to
build. The hook and the pi extension never wait for a build.
