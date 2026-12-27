---
description: Which files, symbols and tests a task touches
argument-hint: "<task>"
---

Run:

```bash
ckg map - <<'TASK'
$ARGUMENTS
TASK
```

Read the files under "Start here" first; "Connected files" are the ones a change
there tends to reach. The map is a starting point: verify it against the code.
"no map" means the task names nothing in this code. Retry with identifiers,
file names or an error message.
