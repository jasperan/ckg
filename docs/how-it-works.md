# How it works

```text
source files ──▶ facts per file ──▶ graph of files and symbols ──▶ ranked files, symbols, tests
git history  ──▶ co-changes     ──▶          (~/.cache/ckg)    ──▶ impact of a change
```

## The graph

Two kinds of nodes, files and symbols (functions, methods, classes, interfaces, types), and eight kinds
of edges:

| Edge | From → to | Source |
|---|---|---|
| `contains` | file → symbol | the syntax tree |
| `import` | file → file, file → imported symbol | import statements, `require`, dynamic `import()` |
| `call` | symbol or file → symbol | calls, `new`, JSX elements, decorators |
| `possible_call` | symbol or file → method | a method call on a value of unknown type |
| `reference` | symbol or file → symbol | a function passed on, a property read, a class in `except` or `isinstance` |
| `extends` | class → base class | class declarations |
| `override` | method → the method it replaces | inheritance |
| `co_edit` | file ↔ file, weighted | commits that changed both |

### Which calls count

A call becomes an edge when its target can be named: something the file defines or imports, a method
reached through `self`, `this` or `super`, an attribute of an imported module, or a method on a value
whose class is visible from a constructor, an annotation or a declared return type. A name
that a parameter or local variable shadows is not linked, and a type in an annotation is not a use.

A method call on a value of unknown type becomes a `possible_call` when exactly one class within reach of the
file, or one class and the subclasses overriding it, defines that method, and no builtin type does. Reports
say "possibly uses", and nothing further is derived from it. Nothing is ever matched by bare name across
the whole tree: on a real project that would link every `x.get()` to every `get`.

In TypeScript and JavaScript, imports go through `paths`, `baseUrl` and `extends` of the nearest `tsconfig.json`,
packages of the same workspace, `index` files and re-exports.

The price is missing edges where code is dynamic. The reports say "used by", not "used only by".

### Which commits count

The last 5,000 commits, without merges and without commits that touched more than 10 source files, which are
renames and reformatting more often than related work. How strongly two files belong together is the
commits they share over the geometric mean of their own commits, discounted when there are few. A
changelog that changes with everything is close to nothing.

## Ranking files for a task

1. **Words.** BM25 over three fields: path, names defined, and full text. Identifiers count both whole
   and split (`shouldSetCookie` is also `should`, `set`, `cookie`), lightly stemmed. The first line of a
   task counts more than the rest.
2. **Quotes.** A path, module, traceback line or identifier in the task lifts the file it points to. An
   identifier lifts the file that defines it, less when many do.
3. **Priors.** Tests, docs, examples and vendored code rank lower unless the task is about them.
4. **Graph.** Personalized PageRank, restarted at the best word matches, over the files within two edges
   of them. This moves files that several matches depend on.

On the benchmark the words do most of the work: the graph moves file ranking by a point or two. It earns its place in
what words cannot answer: connected files, callers, co-changes and tests.

If the task quotes no name or path of the code, and the best matches share too little with it once chores and
small talk ("fix the bug", "looks good") are set aside, there is no map.

## Symbols and tests

Inside a file, symbols are ranked by their name, signature, first sentence and body against the task.

Tests are ranked by four signals: whether they changed together with the files, whether they call or
import them, whether they reach them through one other file, and whether their paths look alike. With a
task, the test's own text counts too.

## Impact

For a changed symbol, its users are everything that calls or imports it, or that calls the base class
method it overrides; for a constructor, everything that creates the class. From there calls are followed three steps further. For a
whole file, its users are the files that import it or call into it. 

From a git diff, the changed lines on both sides decide which symbols changed. New files count, imports and
comments do not. For what was deleted, renamed or moved away, ckg reads the old version of the file and lists the
code that still uses the old name. Tests that the diff itself changes come first in the list of tests.

## Staying current

The graph is checked against the working tree on every use: file list, sizes, modification times and
`HEAD`. Only edited files are parsed again. New commits are added to the known history instead of reading
it all again. When files appear or disappear, or a `tsconfig.json` or `package.json` changes, everything is parsed again,
because unchanged imports may now lead elsewhere.

## Text from your repository

Paths, docstrings and signatures in a map come from files that others may have written. They are shown on
one line, cut to a fixed length, without markdown structure or invisible characters, under a header saying
they are data. That limits prompt injection. It does not rule it out: your agent reads the same files anyway.
