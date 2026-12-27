# Security

Please report vulnerabilities [privately on GitHub](https://github.com/jasperan/ckg/security/advisories/new),
not in a public issue. You will get an answer within a week. Fixes go into the latest release.

What ckg does that is worth knowing:

- It reads source files and runs these git commands in your project, none of which change it: `ls-files`,
  `log`, `diff`, `show`, `rev-parse`, `merge-base`. It never runs or imports the project's code.
- It writes only to its cache, `~/.cache/ckg/` (readable by you alone), and to `.ckg/pi.json` or
  `~/.config/ckg/` when you change a setting. A graph that comes with a repository is not read.
- `ckg` itself makes no network connections, except to the Oracle database you configure, and to download a model if
  you install an embedding backend and turn it on.
- The npm package and the pi extension install ckg's Python dependencies into their own directory, which downloads
  them from PyPI. `CKG_SKIP_POSTINSTALL=1` and `CKG_SKIP_SETUP=1` turn that off.
- Text from the repository that reaches an agent is reduced to single short lines without markdown
  structure. Treat a map of untrusted code with the same care as the code itself.
